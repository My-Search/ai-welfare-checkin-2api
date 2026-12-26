"""聚合路由「规则方式」成员同步。

手动方式由用户拖拽/增删成员；规则方式以 ``entry_models.member_rules`` 为
成员的**唯一来源**：命中的模型加入，不再命中的成员移除。

- 规则每行一条；``平台/模型`` 两侧支持 ``*`` 通配（``workbuddy/*``、
  ``*/glm-*``）。不写 ``/`` 时按「平台名或模型名关键字」匹配：
  ``kimi`` 命中所有模型名含 kimi 的模型，``workbuddy`` 命中该平台全部模型。
  ``#`` 开头为注释。
- **排序**：先按账号管理页拖拽保存的平台优先级，同平台再按规则行序 / 目录
  顺序。平台优先级是同步时的默认排序（``services.platform_order``）。
- **同步触发**：管理页手动「保存并同步」；以及新平台/新账号加入时由调用方
  触发 ``platform_joined``（后台线程，失败不影响主流程）。
- **对账边界**：
  - 成员是否命中规则只看「平台/模型」本身，与目录能否拉取无关：不命中的
    成员一律移除，不会因为上游抖动残留。
  - 目录为空（回退静态表 / 尚未拉取）只影响「加入」：目录里看不到的命中
    成员保留；目录能确证完整（动态拉取成功 / 平台内置表）时，命中但已被
    上游下架的成员也移除。
  - 规则为空 = 没有命中任何模型：手动同步会清空成员（前端二次确认）。
"""
import fnmatch
import threading
import time
from dataclasses import dataclass

from ... import db, platforms as platform_registry
from . import catalog, member_stats, routing

MEMBER_MANUAL = "manual"
MEMBER_RULE = "rule"
MEMBER_MODES = (MEMBER_MANUAL, MEMBER_RULE)

# 规则文本上限：一行一条，足以覆盖常用平台/模型组合；超限在保存时就拒绝。
RULES_MAX_BYTES = 8000
RULES_MAX_LINES = 200

# 同一入口的同步串行：手动同步与「新平台加入」后台同步不应并发写成员。
_SYNC_LOCKS: dict[str, threading.Lock] = {}
_SYNC_LOCKS_GUARD = threading.Lock()


def _sync_lock(entry_id: str) -> threading.Lock:
    with _SYNC_LOCKS_GUARD:
        lock = _SYNC_LOCKS.get(entry_id)
        if lock is None:
            lock = threading.Lock()
            _SYNC_LOCKS[entry_id] = lock
        return lock


@dataclass(frozen=True)
class Rule:
    """一条规则；``bare`` 表示没写 ``/``，按平台名或模型名关键字匹配。"""

    platform: str
    model: str
    bare: bool = False


def parse_rules(text: str) -> list[Rule]:
    """解析规则文本 → ``[Rule, ...]``；非法行抛 ValueError。"""
    rules: list[Rule] = []
    for line_no, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        platform, sep, model = line.partition("/")
        if sep:
            platform = platform.strip() or "*"
            model = model.strip() or "*"
            if not platform or not model:
                raise ValueError(f"第 {line_no} 行规则不合法：{line}")
            rules.append(Rule(platform, model))
        else:
            # 不写「/」是关键字：平台名命中 = 该平台全部模型；否则按模型名
            # 关键字跨平台匹配（见 ``_rule_hit``）。
            rules.append(Rule(line, "*", bare=True))
    if len(rules) > RULES_MAX_LINES:
        raise ValueError(f"规则不能超过 {RULES_MAX_LINES} 行")
    return rules


def validate_rules(text: str) -> str:
    """校验并归一规则文本（空文本合法，表示规则方式下没有成员）。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text.encode("utf-8")) > RULES_MAX_BYTES:
        raise ValueError(f"规则不能超过 {RULES_MAX_BYTES} 字节")
    parse_rules(text)
    return text


def _platform_aliases(user_id: str, platform: str) -> set[str]:
    """规则可命中的平台写法：平台 key / 路由别名 / 自定义提供商前缀 / 显示名。"""
    aliases = {platform}
    p = platform_registry.get(platform)
    if p is not None:
        aliases.update(p.spec.aliases)
    try:
        aliases.add(catalog.model_prefix(user_id, platform))
    except Exception:
        pass
    try:
        aliases.add(catalog.platform_label(user_id, platform))
    except Exception:
        pass
    return {str(a).casefold() for a in aliases if a}


def _platform_hit(pattern: str, aliases: set[str]) -> bool:
    pat = pattern.casefold()
    return any(fnmatch.fnmatchcase(alias, pat) for alias in aliases)


def _model_hit(pattern: str, model_lc: str) -> bool:
    return fnmatch.fnmatchcase(model_lc, pattern.casefold())


def _keyword_hit(keyword: str, model_lc: str) -> bool:
    """裸关键字按「包含」匹配模型名（两侧补 ``*``，显式通配依旧生效）。"""
    return _model_hit(f"*{keyword}*", model_lc)


def _rule_hit(rule: Rule, aliases: set[str], model_lc: str) -> bool:
    """规则是否命中某平台的某个模型（``model_lc`` 已 casefold）。

    裸关键字先按平台匹配（``workbuddy`` = 整平台）；平台名不命中时再按模型
    名关键字匹配（``kimi`` = 跨平台全部 kimi 模型）。
    """
    if rule.bare:
        return (_platform_hit(rule.platform, aliases)
                or _keyword_hit(rule.platform, model_lc))
    return (_platform_hit(rule.platform, aliases)
            and _model_hit(rule.model, model_lc))


def _first_matching_rule(rules: list[Rule], aliases: set[str],
                         model: str) -> int | None:
    """返回首个命中的规则行号（行序即同平台内的优先顺序）；无命中返回 None。"""
    model_lc = model.casefold()
    for idx, rule in enumerate(rules):
        if _rule_hit(rule, aliases, model_lc):
            return idx
    return None


def _member_hit(rules: list[Rule], aliases: set[str], model: str) -> bool:
    """已存在的成员是否仍被某条规则命中（与目录无关）。"""
    return _first_matching_rule(rules, aliases, model) is not None


def _rules_may_hit_platform(rules: list[Rule], aliases: set[str]) -> bool:
    """该平台是否**可能**被规则命中（裸关键字可命中任意平台的模型）。"""
    return any(rule.bare or _platform_hit(rule.platform, aliases)
               for rule in rules)


def _summary(added: int, removed: int, total: int, evaluated: int) -> str:
    changes = []
    if added:
        changes.append(f"新增 {added}")
    if removed:
        changes.append(f"移除 {removed}")
    if changes:
        return f"{' · '.join(changes)} · 共 {total} 个成员"
    if not evaluated:
        return f"未发现可同步的模型清单 · 共 {total} 个成员"
    return f"无变化 · 共 {total} 个成员"


def _member_platforms(members: list[dict]) -> list[str]:
    """成员里出现过的平台（保持首次出现顺序）。"""
    out: list[str] = []
    for m in members:
        if m["platform"] not in out:
            out.append(m["platform"])
    return out


def sync_entry(user_id: str, entry_id: str, *, refresh: bool = False,
               platforms: set[str] | None = None) -> dict:
    """按规则同步一个入口模型的成员（幂等）。

    ``refresh`` 会先强制拉取**可能命中规则**的平台模型清单；``platforms``
    用于「新平台加入」这类只同步局部平台的场景。返回 ``{added, removed,
    total, evaluated, summary}``。
    """
    with _sync_lock(entry_id):
        entry = db.get_entry_model(entry_id, user_id)
        if not entry:
            raise ValueError("入口模型不存在")
        if (entry.get("member_mode") or MEMBER_MANUAL) != MEMBER_RULE:
            raise ValueError("当前为手动方式，不需要规则同步")
        rules = parse_rules(entry.get("member_rules") or "")
        # 空规则合法：规则方式下没有规则 = 没有成员，由手动同步清空。

        all_platforms = list(catalog.user_platforms(user_id))
        members = db.list_entry_members(entry_id, user_id)
        wanted_platforms = set(platforms or ())
        candidates = [pf for pf in all_platforms
                      if not wanted_platforms or pf in wanted_platforms]
        if not wanted_platforms:
            # 入口里残留的平台（平台已下线 / 提供商已删除）也要参与对账，否则
            # 规则收窄后它们会永远留在成员列表里。
            candidates += [pf for pf in _member_platforms(members)
                           if pf not in candidates]

        aliases_by_platform = {pf: _platform_aliases(user_id, pf)
                               for pf in candidates}
        hit_platforms = [pf for pf in candidates
                         if _rules_may_hit_platform(rules,
                                                    aliases_by_platform[pf])]

        if refresh and hit_platforms:
            try:
                # 平台间并发拉取；失败走 model_entries 的静态兜底，不中断同步
                catalog.refresh_platforms(user_id, hit_platforms)
            except Exception:
                pass

        members = db.list_entry_members(entry_id, user_id)
        by_key = {f"{m['platform']}/{m['model']}": m for m in members}
        added = removed = evaluated = 0
        desired_by_platform: dict[str, list[str]] = {}

        # 全量手动同步按「当前规则」对账所有平台：规则收窄后，原来有成员、
        # 现在不再命中的平台也要移除。局部同步（``platforms`` 指定）只看
        # 可能命中的目标平台，不动其它配置。
        eval_platforms = hit_platforms if wanted_platforms else candidates
        for pf in eval_platforms:
            aliases = aliases_by_platform.get(pf) or _platform_aliases(user_id, pf)
            info = catalog.model_entries(user_id, pf)
            models = [str(m.get("id") or "").strip()
                      for m in info.get("models") or []]
            models = [m for m in dict.fromkeys(models) if m]
            if models:
                evaluated += 1

            # 目录命中的模型 → 期望加入顺序（规则行序 → 目录顺序）。
            ranked = []
            for catalog_pos, model in enumerate(models):
                rule_idx = _first_matching_rule(rules, aliases, model)
                if rule_idx is not None:
                    ranked.append((rule_idx, catalog_pos, model))
            ranked.sort(key=lambda item: (item[0], item[1]))
            wanted = list(dict.fromkeys(model for _, _, model in ranked))

            existing = [m for m in members if m["platform"] == pf]
            kept = []
            for m in existing:
                if not _member_hit(rules, aliases, m["model"]):
                    # 不命中的成员与目录无关：规则说不要，就移除。
                    db.delete_entry_member(m["id"], user_id)
                    member_stats.forget(entry_id, m["id"])
                    by_key.pop(f"{pf}/{m['model']}", None)
                    removed += 1
                else:
                    kept.append(m)

            # 目录能确证完整时，命中但已被上游下架的成员也移除；回退静态表
            # / 目录为空时保留命中的成员，避免一次上游抖动把成员清空。
            authoritative = bool(models) and info.get("source") in (
                "dynamic", "builtin")
            if authoritative:
                wanted_set = set(wanted)
                for m in list(kept):
                    if m["model"] in wanted_set:
                        continue
                    db.delete_entry_member(m["id"], user_id)
                    member_stats.forget(entry_id, m["id"])
                    by_key.pop(f"{pf}/{m['model']}", None)
                    kept.remove(m)
                    removed += 1

            kept_ids = [m["id"] for m in kept]
            added_ids: list[str] = []
            for model in wanted:
                key = f"{pf}/{model}"
                if key in by_key:
                    continue
                mid = db.add_entry_member(entry_id, user_id, pf, model)
                by_key[key] = {"id": mid, "platform": pf, "model": model}
                added_ids.append(mid)
                added += 1

            if authoritative:
                desired_by_platform[pf] = [
                    by_key[f"{pf}/{model}"]["id"] for model in wanted]
            else:
                # 兜底清单不是全貌：既有命中成员保持原相对顺序，新增垫后。
                desired_by_platform[pf] = kept_ids + added_ids

        # 全量排序：已知平台按优先级；未评估平台保留成员相对顺序；未知平台垫尾。
        members = db.list_entry_members(entry_id, user_id)
        by_platform: dict[str, list[dict]] = {}
        for m in members:
            by_platform.setdefault(m["platform"], []).append(m)
        order_platforms = all_platforms + [
            pf for pf in by_platform if pf not in all_platforms]
        desired: list[str] = []
        for pf in order_platforms:
            if pf in desired_by_platform:
                desired.extend(desired_by_platform[pf])
            else:
                desired.extend(m["id"] for m in by_platform.get(pf, []))
        db.reorder_entry_members(entry_id, user_id, desired)

        total = len(members)
        summary = _summary(added, removed, total, evaluated)
        db.update_entry_model(entry_id, user_id,
                              last_synced_at=time.time(),
                              last_sync_summary=summary)
        routing.invalidate(user_id)
        return {"added": added, "removed": removed, "total": total,
                "evaluated": evaluated, "summary": summary}


def sync_rule_entries(user_id: str, *, refresh: bool = False,
                      platforms: set[str] | None = None) -> list[dict]:
    """同步该用户全部规则方式入口（供后台触发/测试用）。"""
    out = []
    for entry in db.list_entry_models(user_id):
        if (entry.get("member_mode") or MEMBER_MANUAL) != MEMBER_RULE:
            continue
        try:
            out.append(sync_entry(user_id, entry["id"], refresh=refresh,
                                  platforms=platforms))
        except Exception as exc:  # noqa: BLE001 - 单个入口失败不拖垮其余
            print(f"[聚合路由] 规则同步失败 {entry['id']}: {exc}")
    return out


def platform_joined(user_id: str, platform: str) -> None:
    """新平台/新账号加入：后台同步该用户可能命中此平台的规则入口。

    调用方（添加账号 / 新建提供商）无需等待，也不应被同步失败打断。
    """
    if not user_id or not platform:
        return
    threading.Thread(target=_platform_joined_worker, name="entry-rule-sync",
                     args=(user_id, platform), daemon=True).start()


def platform_installed(platform: str) -> None:
    """全局新平台安装/启用：后台对齐**所有用户**的规则入口。"""
    if not platform:
        return
    threading.Thread(target=_platform_installed_worker, name="entry-rule-sync-all",
                     args=(platform,), daemon=True).start()


def platform_removed(platforms) -> dict:
    """平台卸载/停用：立即摘掉**所有用户**入口里指向这些平台的成员。

    手动方式没有同步机制，残留成员只能靠这条钩子清；规则方式其实会被
    ``sync_entry`` 的对账移除，但那要等下次同步——卸载时统一摘掉，随后
    再同步也不会有历史包袱。清完失效路由缓存，反代热路径立即感知。
    """
    keys = {str(p or "").strip() for p in (platforms or ())}
    keys.discard("")
    if not keys:
        return {"removed": 0, "entries": 0}
    removed = entries_touched = 0
    for user in db.list_users():
        uid = user["id"]
        routing.invalidate(uid)
        for entry in db.list_entry_models(uid):
            members = db.list_entry_members(entry["id"], uid)
            doomed = [m for m in members if m["platform"] in keys]
            if not doomed:
                continue
            for m in doomed:
                db.delete_entry_member(m["id"], uid)
                member_stats.forget(entry["id"], m["id"])
            removed += len(doomed)
            entries_touched += 1
            if (entry.get("member_mode") or MEMBER_MANUAL) == MEMBER_RULE:
                # 规则方式立即按当前规则重排剩余成员（不再命中也会在
                # 这里被顺带清掉）；失败留给下次同步兜底。
                try:
                    sync_entry(uid, entry["id"])
                except Exception as exc:  # noqa: BLE001 - 单入口失败不拖垮
                    print(f"[聚合路由] 平台移除后重排失败 {entry['id']}: {exc}")
    routing.invalidate()
    return {"removed": removed, "entries": entries_touched}


def _platform_joined_worker(user_id: str, platform: str) -> None:
    try:
        aliases = _platform_aliases(user_id, platform)
        for entry in db.list_entry_models(user_id):
            if (entry.get("member_mode") or MEMBER_MANUAL) != MEMBER_RULE:
                continue
            try:
                rules = parse_rules(entry.get("member_rules") or "")
            except ValueError:
                continue
            if not rules or not _rules_may_hit_platform(rules, aliases):
                continue
            try:
                sync_entry(user_id, entry["id"], refresh=True,
                           platforms={platform})
            except Exception as exc:  # noqa: BLE001
                print(f"[聚合路由] 新平台规则同步失败 {entry['id']}: {exc}")
    except Exception as exc:  # noqa: BLE001 - 后台触发绝不能冒到主流程
        print(f"[聚合路由] 新平台规则同步异常：{exc}")


def _platform_installed_worker(platform: str) -> None:
    try:
        for user in db.list_users():
            _platform_joined_worker(user["id"], platform)
    except Exception as exc:  # noqa: BLE001
        print(f"[聚合路由] 新平台安装规则同步异常：{exc}")