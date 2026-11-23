#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml", "tomlkit"]
# ///
"""プロジェクトの Claude Code / Codex の設定へ、YAML 定義を追記 (-r で洗い替え) する。

- 既に同じ設定があれば SKIP、無いものだけ追加 (既存の値は変更しない)
- 先に書き込み先と差分を表示し、確認 (y) を取ってから書き込む
- 複数のプリセット (settings/<name>.yaml) は 1 つにまとめる
- 省略時 (default) は settings/common.yaml と settings/local/common.yaml だけ (あるものだけ)
- `all` を指定すると設定ディレクトリのうち、最上位に `agent_settings: true` を書いた YAML すべて
  (無関係な YAML を巻き込まないための印)
- 名前 (go / go.yaml) を指定したら、そのファイルだけ (common は自動追加しない)

YAML は Claude Code の settings.json と同じ構造で書く:
  agent_settings: true     # プリセットの印 (ディレクトリ走査の対象にする。設定には出力されない)
  sandbox:
    filesystem:
      allowWrite: [~/.config/tool_state]
  permissions:
    allow: ["Bash(git status *)", "WebFetch(domain:github.com)"]
  hooks:
    PostToolUse:
      - matcher: Edit
        hooks: [{type: command, command: "make fmt"}]
  env: {FOO: bar}          # その他のキーも settings.json へそのままマージ
  codex:                   # Codex 専用 (config.toml へそのままマージ)
    model: gpt-5
    hooks:                 # codex.hooks だけは config.toml ではなく hooks.json へ (共通 hooks に重ねる)
      Stop:
        - hooks: [{type: command, command: "~/.codex/x.sh", timeout: 3000}]
  claude:                  # Claude 専用 (settings.json へトップレベルとしてマージ。Codex には渡らない)
    hooks:
      PostToolUse:
        - matcher: Edit
          hooks: [{type: command, command: "make fmt"}]

IMPORT (common.yaml だけで有効):
  permissions:
    allow:
      - Bash(ls *)
      - IMPORT(gh)     # 同じディレクトリの gh.yaml の permissions.allow の要素をここへ展開
    ask: IMPORT(gh)    # mapping の値が IMPORT の場合は gh.yaml の同セクションの値で置換
  (セクション = キーのパス。gh.yaml に該当セクションが無ければ何も入らない)

マージ規則: dict は再帰、list は和集合 (hooks は matcher+command 単位)、scalar は未設定時のみ設定
(既存値と異なる場合は上書きせず警告)。permissions は allow/ask/deny 間の競合もスキップする。

Codex への変換:
  sandbox.filesystem.allowWrite -> config.toml [sandbox_workspace_write].writable_roots (~ は展開)
  permissions の Bash(...)      -> rules/default.rules の prefix_rule (Bash 以外は無視)
  hooks / codex.hooks           -> hooks.json (構造は同じ。イベント名の違いは確認すること)
  codex:                        -> config.toml
  上記以外のキーは Claude のみ (無視した内容は表示)

洗い替え (-r / --replace):
  追記ではなく、対象ファイルを YAML から生成した内容で丸ごと置き換える (YAML に無い既存設定は消える)。
  削除される項目は `- ` で表示してから確認を取る。YAML 由来の設定が無い対象ファイル
  (例: Codex の hooks.json / rules) は触らない。

逆方向 (適用先にあって YAML に無い設定の抽出, Claude のみ):
  agent_settings.py -x -s user           # ~/.claude/settings.json のうち settings/ に無いものを YAML で表示

書式チェック:
  agent_settings.py all -l               # 全 YAML を lint (書き込みなし。問題があれば exit 1)

usage:
  agent_settings.py                      # common.yaml (+ local/common.yaml) だけを cwd へ
  agent_settings.py all                  # settings/ 内の全 YAML を cwd へ
  agent_settings.py flutter go -n        # 指定分だけ、dry-run
  agent_settings.py go.yaml              # 拡張子付きでも可 (settings/go.yaml だけ)
  agent_settings.py common go            # common も欲しいときは明示する
  agent_settings.py -y                   # 確認なしで書き込み
  agent_settings.py -r -n                # 洗い替え (YAML に無い既存設定は削除) の差分だけ確認
  agent_settings.py all -d ./            # カレントの YAML のうち `agent_settings: true` があるものだけ
  agent_settings.py -d ./podman.yml      # ディレクトリではなく YAML ファイル 1 つだけを適用 (マーカー不要)
  agent_settings.py -d ~/x/settings -w ~/proj -s local -t claude
"""
from __future__ import annotations

import argparse
import copy
import difflib
import json
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

import tomlkit
import yaml

SCOPES = ("workspace", "local", "user")
TARGETS = ("claude", "codex")
DECISIONS = ("allow", "ask", "deny")
CODEX_DECISION = {"allow": "allow", "ask": "prompt", "deny": "forbidden"}
DEFAULT_DIR = Path(__file__).resolve().parent / "settings"
# プリセット YAML の最上位に `agent_settings: true` を書いたものだけをディレクトリ走査の対象にする
# (compose.yaml など無関係な YAML を巻き込まないため)。マージ時にこのキーは取り除く。
MARKER = "agent_settings"
# 設定ディレクトリ直下のこのサブディレクトリは、このマシン専用(git管理外)のプリセット置き場
LOCAL_DIRNAME = "local"


# ---------- 入力 ----------
def is_preset(path: Path) -> bool:
    try:
        raw = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, UnicodeDecodeError):
        return False
    return isinstance(raw, dict) and raw.get(MARKER) is True


def collect_presets(base: Path) -> list[Path]:
    """base がファイルならそれ 1 つ (マーカー不要)、ディレクトリなら直下でマーカーのある YAML だけ。"""
    if base.is_file():
        return [base]
    if not base.is_dir():
        sys.exit(f"error: {base} が見つかりません (ディレクトリまたは YAML ファイルを指定してください)")
    files = []
    # base/local/ はこのマシン専用 (git管理外) のプリセット置き場。直下の後に読み込む
    candidates = sorted([*base.glob("*.yaml"), *base.glob("*.yml")])
    candidates += sorted([*(base / LOCAL_DIRNAME).glob("*.yaml"), *(base / LOCAL_DIRNAME).glob("*.yml")])
    for f in candidates:
        if is_preset(f):
            files.append(f)
        else:
            print(f"skip: {f} (最上位に `{MARKER}: true` が無いためプリセット対象外)")
    return files



def find_preset(name: str, base: Path) -> Path:
    p = Path(name).expanduser()
    has_ext = p.suffix in (".yaml", ".yml")
    if has_ext and p.is_file():
        return p
    # `go` でも `go.yaml` でも settings/ (または settings/local/) の該当ファイルだけを指せる
    exts = ("",) if has_ext else (".yaml", ".yml")
    for d in (base, base / LOCAL_DIRNAME):
        for ext in exts:
            c = d / f"{name}{ext}"
            if c.is_file():
                return c
    sys.exit(f"error: {name} が {base} (または {base / LOCAL_DIRNAME}) に見つかりません (.yaml/.yml)")


IMPORT_RE = re.compile(r"^IMPORT\(\s*([^()\s]+)\s*\)$")


def import_name(v) -> str | None:
    m = IMPORT_RE.match(v.strip()) if isinstance(v, str) else None
    return m.group(1) if m else None


def lookup_section(tree, keys: list[str]):
    for k in keys:
        if not isinstance(tree, dict) or k not in tree:
            return None
        tree = tree[k]
    return tree


def expand_imports(node, keys: list[str], src: Path, cache: dict):
    """common.yaml 限定: `IMPORT(name)` を、同じディレクトリの name.yaml の同じセクション (キーのパスが同じ箇所) の内容で置き換える。
    - list の要素が IMPORT(name) -> name.yaml の同セクション (list) の要素をその位置へ展開
    - mapping の値が IMPORT(name) -> name.yaml の同セクションの値で置換"""
    def section(name: str):
        if name not in cache:
            p = find_preset(name, src.parent)
            raw = yaml.safe_load(p.read_text()) or {}
            if not isinstance(raw, dict):
                sys.exit(f"error: {p}: 最上位は mapping にしてください")
            raw.pop(MARKER, None)
            cache[name] = raw
        sec = copy.deepcopy(lookup_section(cache[name], keys))
        print(f"  import: {name} <- {'.'.join(keys) or '(top)'}" + ("" if sec is not None else " (該当セクションなし)"))
        return sec

    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            name = import_name(v)
            out[k] = section(name) if name else expand_imports(v, [*keys, str(k)], src, cache)
        return out
    if isinstance(node, list):
        out = []
        for item in node:
            name = import_name(item)
            if not name:
                out.append(expand_imports(item, keys, src, cache))
                continue
            sec = section(name)
            if isinstance(sec, list):
                out.extend(sec)
            elif sec is not None:
                sys.exit(f"error: {src}: IMPORT({name}) の {'.'.join(keys)} が list ではありません")
        return out
    return node


def load_preset(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        sys.exit(f"error: {path}: 最上位は mapping にしてください")
    raw.pop(MARKER, None)  # 識別用のキーは設定として出力しない
    if path.stem == "common":  # IMPORT(name) は common.yaml だけで使える
        raw = expand_imports(raw, [], path, {})
    return raw


def norm(v):
    """比較用の正規化: ~ 展開・末尾 / 除去 (文字列以外はそのまま)。"""
    if isinstance(v, str):
        if v.startswith("Bash("):  # 旧形式 Bash(cmd:*) と Bash(cmd *) は同義
            return re.sub(r":\*\)$", " *)", v)
        return str(Path(v).expanduser()).rstrip("/") or "/"
    return v


def contains(lst, item) -> bool:
    n = norm(item)
    return any(norm(x) == n for x in lst)


def same_hook(a: dict, b: dict) -> bool:
    if "command" in a or "command" in b:
        return a.get("type") == b.get("type") and a.get("command") == b.get("command")
    return a == b


# ---------- 計画 ----------
@dataclass
class Plan:
    target: str
    path: Path
    added: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)  # 洗い替え時に消える項目
    new_text: str | None = None  # 追加があるときだけ書き込み内容が入る


def merge_into(cur, want: dict, plan: Plan, prefix: str = "") -> None:
    """want を cur へ追記マージする。既存値は変更しない。"""
    for k, v in want.items():
        key = f"{prefix}.{k}" if prefix else str(k)
        handler = HANDLERS.get(key)
        if handler:
            handler(cur, k, v, plan, key)
        elif isinstance(v, dict):
            if k not in cur:
                cur[k] = {}
            if not isinstance(cur[k], dict):
                plan.notes.append(f"{key} は mapping ではないためスキップ")
                continue
            merge_into(cur[k], v, plan, key)  # cur[k] を再取得 (tomlkit は代入時にコピーするため)
        elif isinstance(v, list):
            if k not in cur:
                cur[k] = []
            if not isinstance(cur[k], list):
                plan.notes.append(f"{key} は list ではないためスキップ")
                continue
            for item in v:
                if contains(cur[k], item):
                    plan.skipped.append(f"{key}: {item}")
                else:
                    cur[k].append(copy.deepcopy(item))
                    plan.added.append(f"{key}: {item}")
        elif k not in cur:
            cur[k] = v
            plan.added.append(f"{key} = {v!r}")
        elif cur[k] == v:
            plan.skipped.append(f"{key} = {v!r}")
        else:
            plan.notes.append(f"競合のためスキップ: {key} = {v!r} (既存: {cur[k]!r})")


def merge_hooks(cur, k, groups, plan: Plan, key: str) -> None:
    """hooks: {Event: [{matcher?, hooks: [{type, command}]}]} を matcher + command 単位でマージ。"""
    if not isinstance(groups, dict):
        sys.exit(f"error: {key} は mapping (イベント名 → list) にしてください")
    if k not in cur:
        cur[k] = {}
    events = cur[k]
    for event, want_groups in groups.items():
        if event not in events:
            events[event] = []
        lst = events[event]
        for g in want_groups or []:
            label = f"{key}.{event}" + (f"[{g['matcher']}]" if g.get("matcher") else "")
            match = next((x for x in lst if x.get("matcher") == g.get("matcher")), None)
            if match is None:
                lst.append(copy.deepcopy(g))
                for h in g.get("hooks", []):
                    plan.added.append(f"{label}: {h.get('command', h)}")
                continue
            if "hooks" not in match:
                match["hooks"] = []
            for h in g.get("hooks", []):
                if any(same_hook(h, x) for x in match["hooks"]):
                    plan.skipped.append(f"{label}: {h.get('command', h)}")
                else:
                    match["hooks"].append(copy.deepcopy(h))
                    plan.added.append(f"{label}: {h.get('command', h)}")


def merge_permissions(cur, k, perms, plan: Plan, key: str) -> None:
    """permissions.{allow,ask,deny} は decision 間の競合もスキップ。他のキーは通常マージ。"""
    if k not in cur:
        cur[k] = {}
    cp = cur[k]
    rest = {}
    for name, rules in perms.items():
        if name not in DECISIONS:
            rest[name] = rules
            continue
        if name not in cp:
            cp[name] = []
        for rule in rules or []:
            other = next((d for d in DECISIONS if d != name and contains(cp.get(d, []), rule)), None)
            if contains(cp[name], rule):
                plan.skipped.append(f"{key}.{name}: {rule}")
            elif other:
                plan.notes.append(f"競合のためスキップ: {key}.{name}: {rule} (既に {other} にある)")
            else:
                cp[name].append(rule)
                plan.added.append(f"{key}.{name}: {rule}")
    if rest:
        merge_into(cp, rest, plan, key)


HANDLERS = {"hooks": merge_hooks, "permissions": merge_permissions,
            "claude.hooks": merge_hooks, "claude.permissions": merge_permissions,
            "codex.hooks": merge_hooks}


def read_json(path: Path) -> dict:
    if not path.exists() or not path.read_text().strip():
        return {}
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        sys.exit(f"error: {path} が不正な JSON です ({e})")
    if not isinstance(data, dict):
        sys.exit(f"error: {path} の最上位が object ではありません")
    return data


def dump_json(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def flatten(tree, prefix: str = "") -> list[str]:
    """extract_extra の結果などを 1 項目 1 行の表示用文字列にする。"""
    out: list[str] = []
    if isinstance(tree, dict):
        for k, v in tree.items():
            out += flatten(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(tree, list):
        out += [f"{prefix}: {json.dumps(x, ensure_ascii=False, default=str)}" for x in tree]
    elif tree is not None:
        out.append(f"{prefix} = {tree!r}")
    return out


def finish_replace(plan: Plan, old, fresh, render) -> Plan:
    """洗い替え: old (既存) と fresh (YAML のみから生成) の差分を added / removed にし、変更があれば render() を書き込み内容にする。"""
    plan.added = flatten(extract_extra(fresh, old))
    plan.removed = flatten(extract_extra(old, fresh))
    plan.skipped = []
    if plan.added or plan.removed:
        plan.new_text = render()
    return plan


# ---------- Claude ----------
def claude_view(want: dict) -> dict:
    """Claude に適用する内容: 共通部分 (codex / claude 以外) に claude: の中身を重ねたもの。"""
    out: dict = {}
    tmp = Plan("claude", Path())
    merge_into(out, {k: v for k, v in want.items() if k not in ("codex", "claude")}, tmp)
    merge_into(out, copy.deepcopy(want.get("claude") or {}), tmp)
    return out


def plan_claude(path: Path, want: dict, replace: bool = False) -> Plan:
    plan = Plan("claude", path)
    old = read_json(path)
    data = {} if replace else old
    merge_into(data, claude_view(want), plan)
    if replace:
        return finish_replace(plan, old, data, lambda: dump_json(data))
    if plan.added:
        plan.new_text = dump_json(data)
    return plan


# ---------- Codex ----------
def codex_unsupported(want: dict) -> list[str]:
    out = []
    for k, v in want.items():
        if k in ("codex", "claude", "hooks"):
            continue
        if k == "sandbox":
            out += [f"sandbox.{s}" + (f".{t}" if isinstance(sv, dict) else "")
                    for s, sv in (v or {}).items() for t in (sv if isinstance(sv, dict) else [None])
                    if not (s == "filesystem" and t == "allowWrite")]
        elif k == "permissions":
            out += [f"permissions.{s}" for s in (v or {}) if s not in DECISIONS]
        else:
            out.append(k)
    return out


def plan_codex_config(path: Path, want: dict, replace: bool = False) -> Plan:
    plan = Plan("codex", path)
    cw = copy.deepcopy(want.get("codex") or {})
    cw.pop("hooks", None)  # codex.hooks は hooks.json 側 (plan_codex_hooks) で扱う
    roots = ((want.get("sandbox") or {}).get("filesystem") or {}).get("allowWrite") or []
    if roots:  # Codex は ~ を展開しないので絶対パスにする
        cw.setdefault("sandbox_workspace_write", {}).setdefault("writable_roots", []).extend(
            str(Path(r).expanduser()).rstrip("/") or "/" for r in roots)
    if not cw:
        return plan
    text = path.read_text() if path.exists() else ""
    try:
        old = tomlkit.parse(text).unwrap()
        doc = tomlkit.document() if replace else tomlkit.parse(text)
    except Exception as e:
        sys.exit(f"error: {path} が不正な TOML です ({e})")
    if roots:  # 新規作成時に複数行配列で書くため先に作っておく
        t = doc.setdefault("sandbox_workspace_write", tomlkit.table())
        if "writable_roots" not in t:
            arr = tomlkit.array()
            arr.multiline(True)
            t["writable_roots"] = arr
    merge_into(doc, cw, plan)
    if replace:
        return finish_replace(plan, old, doc.unwrap(), lambda: tomlkit.dumps(doc))
    if plan.added:
        plan.new_text = tomlkit.dumps(doc)
    return plan


def plan_codex_hooks(path: Path, want: dict, replace: bool = False) -> Plan | None:
    shared, only = want.get("hooks"), (want.get("codex") or {}).get("hooks")
    if not shared and not only:
        return None
    plan = Plan("codex", path)
    old = read_json(path)
    data = {} if replace else old
    for h in (shared, only):  # 共通 hooks の後に codex 専用 hooks を重ねる
        if h:
            merge_into(data, {"hooks": h}, plan)
    if replace:
        return finish_replace(plan, old, data, lambda: dump_json(data))
    if plan.added:
        plan.new_text = dump_json(data)
    return plan


RULE_RE = re.compile(r'prefix_rule\(\s*pattern\s*=\s*(\[.*?\])\s*,\s*decision\s*=\s*"(\w+)"', re.DOTALL)
BASH_RE = re.compile(r"^Bash\((.*)\)$")


def bash_tokens(rule: str) -> list[str] | None:
    """Claude の Bash(git status *) / Bash(git status:*) / Bash(git status) -> ["git","status"]。"""
    m = BASH_RE.match(rule.strip())
    if not m:
        return None
    body = re.sub(r"(:\*|\s\*)$", "", m.group(1).strip())
    if "*" in body or not body:
        return None
    return shlex.split(body)


def plan_codex_rules(path: Path, want: dict, replace: bool = False) -> Plan | None:
    perms = want.get("permissions") or {}
    if not any(perms.get(d) for d in DECISIONS):
        return None
    plan = Plan("codex", path)
    text = path.read_text() if path.exists() else ""
    existing = {}
    body = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    for m in RULE_RE.finditer(body):
        try:
            existing[tuple(json.loads(m.group(1)))] = m.group(2)
        except (json.JSONDecodeError, TypeError):
            pass
    prev = dict(existing)
    if replace:  # 既存ルールは破棄し、YAML 由来だけで作り直す
        existing, text = {}, ""
    lines = []
    for d in DECISIONS:
        for rule in perms.get(d) or []:
            toks = bash_tokens(rule)
            if toks is None:
                plan.notes.append(f"Codex 未対応のため無視: permissions.{d}: {rule}")
                continue
            cd, key = CODEX_DECISION[d], tuple(toks)
            if key in existing:
                if existing[key] != cd:
                    plan.notes.append(f"競合のためスキップ: {' '.join(toks)} ({cd} だが既に {existing[key]})")
                else:
                    plan.skipped.append(f"{cd}: {' '.join(toks)}")
                continue
            existing[key] = cd
            lines.append(f'prefix_rule(pattern={json.dumps(toks, ensure_ascii=False)}, decision="{cd}")')
            plan.added.append(f"{cd}: {' '.join(toks)}")
    if replace:
        fresh = {" ".join(k): v for k, v in existing.items()}
        old = {" ".join(k): v for k, v in prev.items()}
        return finish_replace(plan, old, fresh, lambda: "".join(l + "\n" for l in lines))
    if lines:
        sep = "" if not text or text.endswith("\n") else "\n"
        plan.new_text = text + sep + "\n".join(lines) + "\n"
    return plan


def plans_codex(scope: str, ws: Path, want: dict, replace: bool = False) -> list[Plan]:
    root = {"user": Path.home(), "workspace": ws}[scope] / ".codex"
    plans = [plan_codex_config(root / "config.toml", want, replace),
             plan_codex_hooks(root / "hooks.json", want, replace),
             plan_codex_rules(root / "rules" / "default.rules", want, replace)]
    plans = [p for p in plans if p is not None]
    un = codex_unsupported(want)
    if un and plans:
        plans[0].notes.append("Codex 未対応 (Claude のみ適用): " + ", ".join(un))
    return plans


def claude_path(scope: str, ws: Path) -> Path:
    return {
        "user": Path.home() / ".claude" / "settings.json",
        "workspace": ws / ".claude" / "settings.json",
        "local": ws / ".claude" / "settings.local.json",
    }[scope]


# ---------- 表示 / 実行 ----------
def show_diff(p: Plan) -> None:
    """ファイル全体の unified diff を表示する (どの行が消える / 増えるかが分かる)。"""
    old = p.path.read_text() if p.path.exists() else ""
    if p.path.suffix == ".json":  # 整形の違いでノイズが出ないよう、書き込み時と同じ整形に揃える
        try:
            old = dump_json(read_json(p.path)) if old.strip() else ""
        except SystemExit:
            pass
    color = sys.stdout.isatty()
    paint = {"-": "\033[31m", "+": "\033[32m", "@": "\033[36m"}
    new = p.new_text or ""
    is_json = p.path.suffix == ".json"
    old_paths, new_paths = (_line_paths(old), _line_paths(new)) if is_json else ([], [])
    out: list[str] = []
    o_no = n_no = 0
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), "現在", "適用後", lineterm="", n=3):
        if line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            o_no, n_no = int(m[1]), int(m[2])
            out.append(line)  # 見出しは最初の変更行が分かってから where を付ける
            hdr = len(out) - 1
            where = None
            continue
        if line[:3] in ("---", "+++") and o_no == 0:
            out.append(line)
            continue
        tag = line[:1]
        if tag in "+-" and where is None:
            ps = new_paths if tag == "+" else old_paths
            i = (n_no if tag == "+" else o_no) - 1
            where = ps[i] if 0 <= i < len(ps) else ""
            if where:
                out[hdr] += f"  [{where}]"
        if tag == "+":
            n_no += 1
        elif tag == "-":
            o_no += 1
        else:
            o_no += 1
            n_no += 1
        out.append(line)
    for line in out:
        c = paint.get(line[:1], "") if color else ""
        print(f"  {c}{line}{chr(27) + '[0m' if c else ''}")


def _line_paths(text: str) -> list[str]:
    """整形済み JSON の各行が属するキーパス (例: permissions.deny) を返す。"""
    stack: list[str] = []
    res: list[str] = []
    for ln in text.splitlines():
        t = ln.strip()
        if t[:1] in "}]" and stack:
            stack.pop()
        res.append(".".join(x for x in stack if x))
        if t.endswith(("{", "[")):
            m = re.match(r'^"((?:[^"\\]|\\.)*)"\s*:', t)
            stack.append(m[1] if m else "")
    return res


def show(plans: list[Plan]) -> None:
    """変更ありのファイルは unified diff (行単位の追加/削除) で表示する。"""
    for p in plans:
        print(f"[{p.target}] {p.path}  ({'変更あり' if p.new_text is not None else '変更なし'})")
        if p.new_text is not None:
            show_diff(p)


def merge_presets(files: list[Path]) -> dict:
    """複数 YAML を 1 つにまとめる (重複・食い違いの検出に merge_into を再利用)。"""
    want: dict = {}
    for f in files:
        print(f"preset: {f}")
        tmp = Plan("preset", f)
        merge_into(want, load_preset(f), tmp)
        for n in tmp.notes:
            print(f"  ! {f.name}: {n}")
    return want


# ---------- 逆方向: 適用先にあって YAML に無いものを抽出 ----------
def extract_extra(cur, want, key: str = ""):
    """cur のうち want に含まれない部分を返す (無ければ None)。マージ規則は merge_into と対応させている。"""
    if key == "hooks" and isinstance(cur, dict) and all(
            isinstance(gs, list) and all(isinstance(g, dict) and isinstance(g.get("hooks", []), list)
                                         and all(isinstance(h, dict) for h in g.get("hooks", []))
                                         for g in gs)
            for gs in cur.values()):  # Claude 形式の hooks だけ専用処理 (config.toml の hooks などは汎用処理へ)
        out = {}
        for event, groups in (cur or {}).items():
            wgroups = (want or {}).get(event) or []
            res = []
            for g in groups:
                wm = next((x for x in wgroups if x.get("matcher") == g.get("matcher")), None)
                hs = [h for h in g.get("hooks", [])
                      if wm is None or not any(same_hook(h, x) for x in wm.get("hooks", []))]
                if hs:
                    res.append({**{k: v for k, v in g.items() if k != "hooks"}, "hooks": hs})
            if res:
                out[event] = res
        return out or None
    if isinstance(cur, dict):
        out = {}
        for k, v in cur.items():
            sub = extract_extra(v, (want or {}).get(k) if isinstance(want, dict) else None,
                                f"{key}.{k}" if key else str(k))
            if sub is not None:
                out[k] = sub
        return out or None
    if isinstance(cur, list):
        w = want if isinstance(want, list) else []
        out: list = []
        for x in cur:
            if not contains(w, x) and not contains(out, x):  # 重複も除く
                out.append(x)
        return out or None
    return None if (isinstance(want, (str, int, float, bool)) and want == cur) else cur


def run_extract(scopes: list[str], ws: Path, want: dict) -> None:
    want = claude_view(want)
    for scope in scopes:
        path = claude_path(scope, ws)
        extra = extract_extra(read_json(path), want)
        print(f"# [claude] {path}")
        if extra:
            print(yaml.safe_dump(extra, allow_unicode=True, sort_keys=False, default_flow_style=False))
        else:
            print("# (YAML に無い設定はありません)\n")


# ---------- lint ----------
TOP_KEYS = {
    "env", "permissions", "hooks", "sandbox", "model", "language", "statusLine", "enabledPlugins",
    "extraKnownMarketplaces", "enableAllProjectMcpServers", "enabledMcpjsonServers", "disabledMcpjsonServers",
    "apiKeyHelper", "cleanupPeriodDays", "includeCoAuthoredBy", "includeGitInstructions", "attribution",
    "forceLoginMethod", "outputStyle", "spinnerTipsEnabled", "alwaysThinkingEnabled", "effortLevel",
    "autoUpdatesChannel", "awsAuthRefresh", "awsCredentialExport", "mcpServers", "theme", "skipWebFetchPreflight",
    "agent_settings", "claude", "codex",
}
PERMISSIONS_KEYS = {*DECISIONS, "additionalDirectories", "defaultMode", "disableBypassPermissionsMode"}
SANDBOX_KEYS = {"enabled", "autoAllowBashIfSandboxed", "allowUnsandboxedCommands", "excludedCommands",
                "filesystem", "network", "ignoreViolations", "enableWeakerNestedSandbox"}
SANDBOX_FS_KEYS = {"allowWrite", "denyWrite", "denyRead", "allowRead"}
SANDBOX_NET_KEYS = {"allowedDomains", "allowUnixSockets", "allowAllUnixSockets", "allowLocalBinding",
                    "httpProxyPort", "socksProxyPort"}
HOOK_EVENTS = {"PreToolUse", "PostToolUse", "PostToolUseFailure", "Notification", "UserPromptSubmit", "Stop",
               "SubagentStop", "SubagentStart", "SessionStart", "SessionEnd", "PreCompact", "PermissionRequest",
               "PermissionDenied"}
RULE_SYNTAX_RE = re.compile(r"^[A-Za-z_][\w.\-]*(\(.*\))?$", re.DOTALL)


def lint_keys(d, known: set[str], where: str, out: list[str]) -> None:
    if not isinstance(d, dict):
        out.append(f"{where}: mapping にしてください (実際: {type(d).__name__})")
        return
    for k in d:
        if k not in known:
            near = difflib.get_close_matches(str(k), known, n=1, cutoff=0.8)
            out.append(f"{where}.{k}: 不明なキー" + (f" (もしかして `{near[0]}`?)" if near else ""))


def lint_str_list(v, where: str, out: list[str]) -> None:
    if not isinstance(v, list):
        out.append(f"{where}: list にしてください (実際: {type(v).__name__})")
    elif bad := [x for x in v if not isinstance(x, str)]:
        out.append(f"{where}: 文字列以外の要素があります: {bad!r}")


def lint_hooks(hooks, where: str, out: list[str]) -> None:
    if not isinstance(hooks, dict):
        out.append(f"{where}: mapping (イベント名 → list) にしてください")
        return
    for event, groups in hooks.items():
        w = f"{where}.{event}"
        if event not in HOOK_EVENTS:
            near = difflib.get_close_matches(str(event), HOOK_EVENTS, n=1, cutoff=0.7)
            out.append(f"{w}: 不明なイベント名" + (f" (もしかして `{near[0]}`?)" if near else ""))
        if not isinstance(groups, list):
            out.append(f"{w}: list にしてください")
            continue
        for i, g in enumerate(groups):
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                out.append(f"{w}[{i}]: `hooks:` の list を持つ mapping にしてください")
                continue
            lint_keys(g, {"matcher", "hooks"}, f"{w}[{i}]", out)
            for j, h in enumerate(g["hooks"]):
                if not isinstance(h, dict) or "type" not in h:
                    out.append(f"{w}[{i}].hooks[{j}]: `type` が必要です")
                elif h["type"] == "command" and not isinstance(h.get("command"), str):
                    out.append(f"{w}[{i}].hooks[{j}]: type=command には `command` (文字列) が必要です")


def lint_settings(d: dict, where: str, out: list[str], nested: bool = False) -> None:
    """Claude の settings.json 相当の部分 (トップレベル / claude:) を検査する。"""
    if nested:
        lint_keys(d, TOP_KEYS - {"claude", "codex", "agent_settings"}, where, out)
    else:
        near_only = [k for k in d if k not in TOP_KEYS]  # トップレベルは未知設定もありうるので typo 候補がある時だけ指摘
        for k in near_only:
            if near := difflib.get_close_matches(str(k), TOP_KEYS, n=1, cutoff=0.8):
                out.append(f"{where}.{k}: 不明なキー (もしかして `{near[0]}`?)")
    pre = f"{where}." if where else ""
    if isinstance(perm := d.get("permissions"), dict):
        lint_keys(perm, PERMISSIONS_KEYS, f"{pre}permissions", out)
        for dec in DECISIONS:
            if dec in perm:
                lint_str_list(perm[dec], f"{pre}permissions.{dec}", out)
                for r in perm[dec] if isinstance(perm[dec], list) else []:
                    if isinstance(r, str) and not RULE_SYNTAX_RE.match(r.strip()):
                        out.append(f"{pre}permissions.{dec}: ルールの書式が不正です: {r!r}")
    elif "permissions" in d:
        out.append(f"{pre}permissions: mapping にしてください")
    if isinstance(sb := d.get("sandbox"), dict):
        lint_keys(sb, SANDBOX_KEYS, f"{pre}sandbox", out)
        if "excludedCommands" in sb:
            lint_str_list(sb["excludedCommands"], f"{pre}sandbox.excludedCommands", out)
        for sub, keys in (("filesystem", SANDBOX_FS_KEYS), ("network", SANDBOX_NET_KEYS)):
            if sub in sb:
                lint_keys(sb[sub], keys, f"{pre}sandbox.{sub}", out)
                for k in (sb[sub] if isinstance(sb[sub], dict) else {}):
                    if k.startswith(("allow", "deny")) and k in keys and k not in (
                            "allowLocalBinding", "allowAllUnixSockets"):
                        lint_str_list(sb[sub][k], f"{pre}sandbox.{sub}.{k}", out)
    elif "sandbox" in d:
        out.append(f"{pre}sandbox: mapping にしてください")
    if "hooks" in d:
        lint_hooks(d["hooks"], f"{pre}hooks", out)
    if "env" in d and not isinstance(d["env"], dict):
        out.append(f"{pre}env: mapping にしてください")


def lint_preset(path: Path) -> list[str]:
    data = load_preset(path)  # common.yaml は IMPORT 展開後を検査する
    out: list[str] = []
    lint_settings(data, "", out)
    if isinstance(c := data.get("claude"), dict):
        lint_settings(c, "claude", out, nested=True)
    elif "claude" in data:
        out.append("claude: mapping にしてください")
    if isinstance(cx := data.get("codex"), dict):
        if "hooks" in cx:
            lint_hooks(cx["hooks"], "codex.hooks", out)
    elif "codex" in data:
        out.append("codex: mapping にしてください")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("presets", nargs="*",
                    help="プリセット名 (settings/<name>.yaml) または YAML のパス。`all` で設定ディレクトリの全 YAML。\n省略時は common.yaml と local/common.yaml だけ")
    ap.add_argument("-d", "--settings-dir", type=Path, default=DEFAULT_DIR,
                    help=f"プリセットのあるディレクトリ、または YAML ファイル (default: {DEFAULT_DIR})\n"
                         f"ディレクトリは最上位に `{MARKER}: true` のある YAML だけが対象。\n"
                         "ファイルを指定した場合はマーカー不要でそのファイルだけを適用する")
    ap.add_argument("-w", "--workspace-dir", type=Path, default=Path.cwd(), help="対象プロジェクト (default: cwd)")
    ap.add_argument("-s", "--scope", choices=SCOPES, action="append",
                    help="workspace(.claude/settings.json) / local(settings.local.json, Claude のみ) / user。"
                         "複数指定可 (default: workspace)")
    ap.add_argument("-t", "--target", choices=(*TARGETS, "all"), default="all")
    ap.add_argument("-x", "--extract", action="store_true",
                    help="逆方向: 適用先 (Claude の settings.json) にあって YAML に無い設定を YAML 形式で表示する (書き込みなし)")
    ap.add_argument("-r", "--replace", action="store_true",
                    help="洗い替え: 追記ではなく、対象ファイルを YAML 由来の内容で置き換える (YAML に無い既存設定は消える)")
    ap.add_argument("-l", "--lint", action="store_true",
                    help="YAML の書式チェックのみ (未知キーの typo / 型 / hooks 構造 / 権限ルール書式)。問題があれば終了コード 1")
    ap.add_argument("-n", "--dry-run", action="store_true", help="表示のみで書き込まない")
    ap.add_argument("-y", "--yes", action="store_true", help="確認なしで書き込む")
    a = ap.parse_args()

    base = a.settings_dir.expanduser()
    if base.is_file():
        if a.presets:
            sys.exit("error: -d にファイルを指定した場合、プリセット名は指定できません")
        files = [base]
    elif "all" in a.presets:
        files = collect_presets(base)
        if not files:
            sys.exit(f"error: {base} に `{MARKER}: true` のある YAML がありません")
    elif a.presets:
        files = [find_preset(n, base) for n in a.presets]
    else:  # default: common.yaml と local/common.yaml だけ (存在するもの)
        files = [c for d in (base, base / LOCAL_DIRNAME) for e in (".yaml", ".yml")
                 if (c := d / f"common{e}").is_file()]
        if not files:
            sys.exit(f"error: {base} に common.yaml / {LOCAL_DIRNAME}/common.yaml がありません "
                     "(全 YAML は `all`、個別は名前で指定)")
    if a.lint:
        bad = 0
        for f in files:
            problems = lint_preset(f)
            bad += len(problems)
            print(f"{'NG' if problems else 'OK'}  {f}")
            for p in problems:
                print(f"  ! {p}")
        sys.exit(1 if bad else 0)
    want = merge_presets(files)
    if not want:
        sys.exit("error: 追加する設定がありません")

    ws = a.workspace_dir.expanduser().resolve()
    if a.extract and a.replace:
        sys.exit("error: --extract と --replace は同時に指定できません")
    if a.extract:
        if a.target == "codex":
            sys.exit("error: --extract は Claude のみ対応です")
        run_extract(list(dict.fromkeys(a.scope or ["workspace"])), ws, want)
        return
    targets = TARGETS if a.target == "all" else (a.target,)
    plans: list[Plan] = []
    for scope in dict.fromkeys(a.scope or ["workspace"]):
        for t in targets:
            if t == "claude":
                plans.append(plan_claude(claude_path(scope, ws), want, a.replace))
            elif scope == "local":
                print("[codex] scope=local は未対応のためスキップ")
            else:
                plans += plans_codex(scope, ws, want, a.replace)

    print()
    show(plans)
    todo = [p for p in plans if p.new_text is not None]
    if not todo:
        print("\n追加する設定はありません")
        return
    if a.dry_run:
        print("\n(dry-run) 書き込みは行いません")
        return
    if not a.yes:
        if not sys.stdin.isatty():
            sys.exit("\nerror: 非対話環境です。-y で書き込むか -n で確認だけにしてください")
        what = "洗い替え (YAML に無い既存設定は削除)" if a.replace else "書き込み"
        if input(f"\n上記 {len(todo)} ファイルへ{what}しますか? [y/N] ").strip().lower() not in ("y", "yes"):
            print("中止しました")
            return
    for p in todo:
        p.path.parent.mkdir(parents=True, exist_ok=True)
        p.path.write_text(p.new_text)
        print(f"wrote {p.path}")


if __name__ == "__main__":
    main()
