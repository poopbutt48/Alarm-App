#!/usr/bin/env python3
"""multi-ai-router: send a prompt to the cheapest *sufficient* model across several
AI providers, and fall back automatically when one runs out of credits/quota.

Stdlib only. API keys are read from environment variables named in the config;
they are never written to disk by this script.

Usage:
  route.py ask -d 3 "prompt"            # difficulty 1 (trivial) .. 5 (hardest)
  route.py ask -d 5 --file task.md --system "You are a careful reviewer"
  route.py plan -d 4                    # show the fallback order, no network
  route.py status                       # keys present, cooldowns, usage today
  route.py reset [provider/model]       # clear cooldown(s)
"""
import argparse, json, os, pathlib, re, subprocess, sys, time, datetime
import urllib.request, urllib.error

SKILL_DIR = pathlib.Path(__file__).resolve().parent
STATE_PATH = pathlib.Path(os.environ.get(
    "MULTI_AI_ROUTER_STATE", pathlib.Path.home() / ".cache/multi-ai-router/state.json"))

RATE_LIMIT_COOLDOWN = 300        # 429 with no Retry-After: probably a per-minute limit
QUOTA_COOLDOWN = 6 * 3600        # quota/credits exhausted: probe again in a few hours
TRANSIENT_COOLDOWN = 60          # 5xx / timeout / network
HARD_FAIL_COOLDOWN = 24 * 3600   # bad key or bad model id: needs a human
QUOTA_WORDS = re.compile(r"quota|credit|billing|insufficient|exceeded|per day|daily|balance", re.I)


# ---------- config / state ----------
def find_config():
    cands = [os.environ.get("MULTI_AI_ROUTER_CONFIG"),
             pathlib.Path.home() / ".config/multi-ai-router/providers.json",
             SKILL_DIR / "providers.json"]
    for c in cands:
        if c and pathlib.Path(c).is_file():
            return pathlib.Path(c)
    sys.exit("No providers.json found. Copy providers.example.json to "
             "~/.config/multi-ai-router/providers.json (or next to route.py), "
             "then fill in your models and enable providers.")


def load_config():
    return json.loads(find_config().read_text())


def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {"cooldown": {}, "usage": {}}


def save_state(st):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE_PATH)


def today():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


# ---------- candidate selection ----------
def candidates(cfg, st, difficulty, strict=False):
    """Return [(key, provider_name, provider_cfg, model_cfg, reason_skipped_or_None)] in try-order."""
    now, day = time.time(), today()
    usable, skipped = [], []
    for pname, p in cfg["providers"].items():
        if not p.get("enabled", False):
            continue
        if p.get("type", "openai") == "openai" and not os.environ.get(p.get("api_key_env", "")):
            skipped.append((pname, "no API key in $%s" % p.get("api_key_env")))
            continue
        for m in p["models"]:
            key = "%s/%s" % (pname, m["id"])
            cd = st["cooldown"].get(key, 0)
            if cd > now:
                skipped.append((key, "cooldown %dm" % ((cd - now) // 60 + 1)))
                continue
            cap = m.get("daily_request_cap")
            used = st["usage"].get(key, {}).get(day, 0)
            if cap and used >= cap:
                skipped.append((key, "local daily cap %d reached" % cap))
                continue
            usable.append((key, pname, p, m, used))
    # sufficient = quality >= difficulty. Use the WEAKEST sufficient model first to
    # preserve strong-model credits; ties -> least used today.
    ok = sorted([u for u in usable if u[3].get("quality", 5) >= difficulty],
                key=lambda u: (u[3].get("quality", 5), u[4]))
    # If nothing sufficient is left, fall back to the strongest remaining (unless strict).
    weaker = sorted([u for u in usable if u[3].get("quality", 5) < difficulty],
                    key=lambda u: (-u[3].get("quality", 5), u[4]))
    order = ok + ([] if strict else weaker)
    return order, skipped


# ---------- calling providers ----------
class CallError(Exception):
    def __init__(self, kind, msg, cooldown):
        super().__init__(msg)
        self.kind, self.cooldown = kind, cooldown


def call_openai(p, m, system, prompt, max_tokens, timeout):
    body = {"model": m["id"], "messages": ([{"role": "system", "content": system}] if system else [])
            + [{"role": "user", "content": prompt}]}
    if max_tokens:
        body["max_tokens"] = max_tokens
    req = urllib.request.Request(
        p["base_url"].rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + os.environ.get(p.get("api_key_env", ""), "")})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
        return data["choices"][0]["message"]["content"] or ""
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")[:500]
        ra = e.headers.get("Retry-After")
        retry = int(ra) if ra and ra.isdigit() else None
        if e.code in (401, 403) and not QUOTA_WORDS.search(text):
            raise CallError("auth", "HTTP %d: %s" % (e.code, text), HARD_FAIL_COOLDOWN)
        if e.code in (402, 429) or (e.code == 403 and QUOTA_WORDS.search(text)):
            quota = e.code == 402 or bool(QUOTA_WORDS.search(text))
            raise CallError("quota" if quota else "rate_limit", "HTTP %d: %s" % (e.code, text),
                            retry or (QUOTA_COOLDOWN if quota else RATE_LIMIT_COOLDOWN))
        if e.code in (400, 404):
            raise CallError("bad_request", "HTTP %d: %s" % (e.code, text), HARD_FAIL_COOLDOWN)
        raise CallError("transient", "HTTP %d: %s" % (e.code, text), retry or TRANSIENT_COOLDOWN)
    except (urllib.error.URLError, TimeoutError, OSError, KeyError, IndexError, ValueError) as e:
        raise CallError("transient", "%s: %s" % (type(e).__name__, e), TRANSIENT_COOLDOWN)


def call_cli(p, m, system, prompt, max_tokens, timeout):
    full = (system + "\n\n" if system else "") + prompt
    cmd = [a.replace("{model}", m["id"]) for a in p["command"]]
    use_arg = any("{prompt}" in a for a in cmd)
    cmd = [a.replace("{prompt}", full) for a in cmd]
    try:
        r = subprocess.run(cmd, input=None if use_arg else full, capture_output=True,
                           text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CallError("transient", str(e), TRANSIENT_COOLDOWN)
    if r.returncode != 0:
        err = (r.stderr or r.stdout)[:500]
        quota = bool(QUOTA_WORDS.search(err))
        raise CallError("quota" if quota else "transient", err,
                        QUOTA_COOLDOWN if quota else TRANSIENT_COOLDOWN)
    return r.stdout


# ---------- commands ----------
def cmd_ask(a, cfg, st):
    prompt = a.prompt or ""
    if a.file:
        prompt += pathlib.Path(a.file).read_text()
    if not prompt and not sys.stdin.isatty():
        prompt = sys.stdin.read()
    if not prompt.strip():
        sys.exit("empty prompt")
    order, skipped = candidates(cfg, st, a.difficulty, a.strict)
    if not order:
        sys.exit("No usable model. Skipped: %s\nRun `route.py status`." % skipped)
    attempts = []
    for key, pname, p, m, _ in order:
        warn = m.get("quality", 5) < a.difficulty
        if a.dry_run:
            print("would try %s (quality %s)%s" % (key, m.get("quality", 5),
                  "  [WEAKER than requested]" if warn else ""))
            continue
        try:
            fn = call_cli if p.get("type") == "cli" else call_openai
            out = fn(p, m, a.system, prompt, a.max_tokens, cfg.get("timeout_seconds", 120))
        except CallError as e:
            st["cooldown"][key] = time.time() + e.cooldown
            save_state(st)
            attempts.append({"model": key, "error": e.kind, "detail": str(e)[:200]})
            print("[router] %s failed (%s) -> cooldown %dm, trying next" %
                  (key, e.kind, e.cooldown // 60), file=sys.stderr)
            continue
        st["usage"].setdefault(key, {}).setdefault(today(), 0)
        st["usage"][key][today()] += 1
        save_state(st)
        meta = {"model": key, "quality": m.get("quality", 5), "difficulty": a.difficulty,
                "weaker_than_requested": warn, "failed_attempts": attempts}
        if warn:
            print("[router] WARNING: only weaker models were available; verify this output.",
                  file=sys.stderr)
        if a.json:
            print(json.dumps({"meta": meta, "output": out}, indent=1))
        else:
            print("[router] answered by %s" % key, file=sys.stderr)
            print(out)
        return
    if not a.dry_run:
        sys.exit("All candidates failed: %s" % json.dumps(attempts, indent=1))


def cmd_plan(a, cfg, st):
    order, skipped = candidates(cfg, st, a.difficulty, a.strict)
    print("Try-order for difficulty %d:" % a.difficulty)
    for i, (key, _, _, m, used) in enumerate(order, 1):
        print("  %d. %s  quality=%s used_today=%d" % (i, key, m.get("quality", 5), used))
    for k, why in skipped:
        print("  skip %s: %s" % (k, why))


def cmd_status(a, cfg, st):
    now = time.time()
    for pname, p in cfg["providers"].items():
        env = p.get("api_key_env")
        key_ok = p.get("type") == "cli" or bool(os.environ.get(env or ""))
        print("%s  enabled=%s key=%s" % (pname, p.get("enabled", False),
              "ok" if key_ok else "MISSING $%s" % env))
        for m in p["models"]:
            k = "%s/%s" % (pname, m["id"])
            cd = st["cooldown"].get(k, 0)
            print("   %-45s q=%s today=%d%s" % (m["id"], m.get("quality", 5),
                  st["usage"].get(k, {}).get(today(), 0),
                  "  COOLDOWN %dm" % ((cd - now) // 60 + 1) if cd > now else ""))


def cmd_reset(a, cfg, st):
    if a.key:
        st["cooldown"].pop(a.key, None)
    else:
        st["cooldown"] = {}
    save_state(st)
    print("cleared")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("ask", "plan"):
        s = sub.add_parser(name)
        s.add_argument("-d", "--difficulty", type=int, choices=range(1, 6), default=3)
        s.add_argument("--strict", action="store_true",
                       help="never fall back to a model weaker than the difficulty")
        if name == "ask":
            s.add_argument("prompt", nargs="?")
            s.add_argument("--file")
            s.add_argument("--system", default=None)
            s.add_argument("--max-tokens", type=int, default=None)
            s.add_argument("--json", action="store_true")
            s.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    r = sub.add_parser("reset")
    r.add_argument("key", nargs="?")
    a = ap.parse_args()
    cfg, st = load_config(), load_state()
    {"ask": cmd_ask, "plan": cmd_plan, "status": cmd_status, "reset": cmd_reset}[a.cmd](a, cfg, st)


if __name__ == "__main__":
    main()
