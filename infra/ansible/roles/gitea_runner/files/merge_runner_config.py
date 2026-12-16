#!/usr/bin/env python3
"""Merge container options (docker.sock + home mounts) into the act_runner
registration config written by `act_runner register`, PRESERVING its
serialization format (G1 wrote JSON at /home/mkanavi/.runner; handle YAML too).

Usage: merge_runner_config.py <config-path> <mount-spec> [<mount-spec> ...]
Mount spec format: src:dst  (e.g. /var/run/docker.sock:/var/run/docker.sock)

Never prints file contents (the registration file contains the runner token).
"""
import json
import sys


def main():
    if len(sys.argv) < 2:
        print("usage: merge_runner_config.py <config> [mount src:dst ...]")
        return 2
    path = sys.argv[1]
    mounts = sys.argv[2:]

    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()

    cfg, fmt = None, None
    try:
        cfg = json.loads(raw)
        fmt = "json"
    except Exception:
        pass
    if cfg is None:
        try:
            import yaml  # PyYAML may be absent on the host
            cfg = yaml.safe_load(raw)
            fmt = "yaml"
        except Exception:
            print("ERROR: cannot parse runner config as JSON or YAML", file=sys.stderr)
            return 1

    if not isinstance(cfg, dict):
        print("ERROR: unexpected runner config structure (not a mapping)", file=sys.stderr)
        return 1

    opts = []
    for spec in mounts:
        if ":" not in spec:
            print(f"ERROR: bad mount spec {spec!r} (want src:dst)", file=sys.stderr)
            return 2
        src, dst = spec.split(":", 1)
        opts.append(f"--mount type=bind,src={src},dst={dst}")

    container = cfg.get("container")
    if not isinstance(container, dict):
        container = {}

    # Preserve any non-mount flags that may already exist; replace --mount tokens.
    existing = str(container.get("options") or "")
    kept = [tok for tok in existing.split() if not tok.startswith("--mount")]
    merged = " ".join(kept + opts)

    container["options"] = merged
    cfg["container"] = container

    if fmt == "json":
        out = json.dumps(cfg, indent=2) + "\n"
    else:
        import yaml
        out = yaml.safe_dump(cfg, default_flow_style=False, sort_keys=True)

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(out)

    print(f"merged {len(opts)} container mount option(s) into {path} ({fmt})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
