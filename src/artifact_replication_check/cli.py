"""Command line entry point: artifact-replication-check -c config.yaml"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

from .compare import EXIT_DRIFT, EXIT_ERROR, RepoResult, check_dns, compare_all, exit_code
from .config import Config, ConfigError, load_config
from .inventory import make_source

RESULT_WORDS = {0: "IN SYNC", 1: "DRIFT FOUND", 2: "ERRORS"}


def _short(items: list[str], limit: int = 15) -> str:
    more = f" ... (+{len(items) - limit} more)" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


def _digest(d: str | None) -> str:
    """Short form for the console (full digests are in --json)."""
    return d[:19] if d else "<missing>"


def render_text(cfg, results, dns, code: int) -> str:
    out = [
        f"Source: {cfg.source.name:<12} {cfg.source.url}",
        f"Target: {cfg.target.name:<12} {cfg.target.url}",
        f"Digests compared: {'yes' if cfg.compare_digests else 'no'}",
        "",
    ]
    width = max(len("REPOSITORY"), *(len(r.name) for r in results))
    out.append(f"{'REPOSITORY':<{width}}  SOURCE  TARGET  MISSING  EXTRA  DIGEST  STATUS")
    for r in results:
        out.append(f"{r.name:<{width}}  {r.source_tags:>6}  {r.target_tags:>6}  "
                   f"{len(r.missing):>7}  {len(r.extra):>5}  {len(r.digest_mismatch):>6}  "
                   f"{r.status}")

    details = []
    for r in results:
        if r.error:
            details.append(f"  {r.name}: ERROR {r.error}")
            continue
        if r.missing_repo:
            details.append(f"  {r.name}: repository missing on target ({len(r.missing)} tags)")
        elif r.missing:
            details.append(f"  {r.name}: missing on target: {_short(r.missing)}")
        if r.extra:
            details.append(f"  {r.name}: only on target: {_short(r.extra)}")
        for m in r.digest_mismatch:
            details.append(f"  {r.name}:{m['tag']} digest differs: "
                           f"source={_digest(m['source'])} target={_digest(m['target'])}")
    if details:
        out += ["", "Details:", *details]

    if dns:
        out.append("")
        if dns.error:
            out.append(f"DNS: ERROR {dns.error}")
        else:
            want = ", ".join(dns.expect_addresses + ([f"CNAME {dns.expect_cname}"]
                                                     if dns.expect_cname else []))
            verdict = "points to target" if dns.matches else "does NOT point to target"
            out.append(f"DNS: {dns.name} -> {dns.canonical} {', '.join(dns.addresses)} "
                       f"(expected {want}): {verdict}")

    out += ["", f"Result: {RESULT_WORDS[code]} (exit {code})"]
    return "\n".join(out)


def _junit_report(results: list[RepoResult], fail_on: str) -> ET.Element:
    suite = ET.Element("testsuite", name="artifact-replication-check", tests=str(len(results)))
    for repo in results:
        # ElementTree escapes markup but not characters forbidden in XML 1.0.
        name = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]",
                      "\ufffd", repo.name)
        case = ET.SubElement(suite, "testcase", classname="replication", name=name)
        code = exit_code([repo], None, fail_on, "pre")
        summary = (f"{repo.status}: missing={len(repo.missing)}, extra={len(repo.extra)}, "
                   f"digest mismatches={len(repo.digest_mismatch)}")
        if code == EXIT_ERROR:
            # Keep endpoint URLs and other diagnostics in the CLI output, not CI artifacts.
            ET.SubElement(case, "error", message="Repository check failed; see CLI output")
        elif code == EXIT_DRIFT:
            ET.SubElement(case, "failure", message=summary)
        ET.SubElement(case, "system-out").text = summary
    suite.set("failures", str(len(suite.findall("testcase/failure"))))
    suite.set("errors", str(len(suite.findall("testcase/error"))))
    return suite


def _check_report_path(path: Path, config_path: str, cfg: Config) -> None:
    inputs = [Path(config_path)]
    for site in (cfg.source, cfg.target):
        if site.kind == "generic" and not site.url.startswith(("http://", "https://")):
            inputs.append(Path(site.url))
    destination = path.resolve()
    if path.exists() and not path.is_file():
        raise ValueError(f"{path} is not a regular file")
    for src in inputs:
        if destination == src.resolve() or (path.exists() and src.exists() and path.samefile(src)):
            raise ValueError(f"{path} is an input file")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="artifact-replication-check",
        description="Verify artifact replication between two sites before/after a DNS cut-over.",
        epilog="Exit codes: 0 in sync, 1 drift found, 2 errors.",
    )
    p.add_argument("-c", "--config", required=True, help="path to the YAML config")
    p.add_argument("--json", action="store_true", help="print a JSON report")
    p.add_argument("--junit", type=Path, metavar="PATH", help="also write a JUnit XML report")
    p.add_argument("--fail-on", choices=["missing", "digest", "any"], default="any",
                   help="which drift makes the exit code 1 (default: any)")
    p.add_argument("--digests", action="store_true",
                   help="compare manifest digests of tags on both sites (overrides config)")
    p.add_argument("--phase", choices=["pre", "post"], default="pre",
                   help="post: fail if the DNS name does not point at the target (default: pre)")
    p.add_argument("--timeout", type=float, help="per-request timeout in seconds (default 10)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config, timeout=args.timeout)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.digests:
        cfg.compare_digests = True

    results = compare_all(make_source(cfg.source), make_source(cfg.target),
                          cfg.repositories, cfg.compare_digests)
    dns = check_dns(cfg.dns, cfg.source.timeout) if cfg.dns else None
    code = exit_code(results, dns, args.fail_on, args.phase)

    if args.junit:
        try:
            _check_report_path(args.junit, args.config, cfg)
            suite = _junit_report(results, args.fail_on)
            ET.ElementTree(suite).write(args.junit, encoding="utf-8", xml_declaration=True)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"cannot write JUnit report: {exc}", file=sys.stderr)
            code = EXIT_ERROR

    if args.json:
        report = {
            "source": {"name": cfg.source.name, "url": cfg.source.url},
            "target": {"name": cfg.target.name, "url": cfg.target.url},
            "compare_digests": cfg.compare_digests,
            "repositories": [asdict(r) | {"status": r.status} for r in results],
            "dns": asdict(dns) if dns else None,
            "result": RESULT_WORDS[code],
            "exit_code": code,
        }
        print(json.dumps(report, indent=2))
    else:
        print(render_text(cfg, results, dns, code))
    return code


if __name__ == "__main__":
    sys.exit(main())
