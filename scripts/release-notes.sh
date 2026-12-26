#!/usr/bin/env bash
# 生成分类版 GitHub Release 说明（新增 / 改进 / 修复 / 维护）。
# 用法：bash scripts/release-notes.sh <tag> > release-notes.md
#
# 设计要点（沿用 ZJPanel 的做法）：
#   - 直接给出「这个版本改了什么」，面板「版本更新」里按版本展示；
#   - 按 Conventional Commits 前缀分类，保留 scope 标注影响模块；
#   - 每个提交展开其正文里的要点行（合并被硬换行拆断的句子）；
#   - 按总字数预算裁剪，避免单篇说明过长。
set -eo pipefail

TAG="${1:-${GITHUB_REF_NAME:-}}"
if [[ -z "$TAG" ]]; then
  echo "用法: $0 <tag>" >&2
  exit 1
fi
if ! git rev-parse -q --verify "refs/tags/${TAG}" >/dev/null; then
  echo "找不到标签: ${TAG}" >&2
  exit 1
fi

REPO="${GITHUB_REPOSITORY:-My-Search/ai-welfare-checkin-2api}"
PER_SECTION_MAX="${RELEASE_NOTES_PER_SECTION:-8}"   # 每类最多条目
BODY_BULLETS="${RELEASE_NOTES_BODY_BULLETS:-4}"     # 每提交最多要点
BULLET_MAX="${RELEASE_NOTES_BULLET_MAX:-110}"       # 单条要点字数上限
TOTAL_BUDGET="${RELEASE_NOTES_BUDGET:-1000}"        # 正文总字数预算

# 上一版：首个版本没有 `tag^{commit}^`，不能展开求值。
PREV=""
if git rev-parse -q --verify "${TAG}^{commit}^" >/dev/null 2>&1; then
  # 只找软件主体版本标签（v<数字>...）；插件独立发版标签 plugin-*-v* 不参与
  PREV="$(git tag --merged "${TAG}^{commit}^" --sort=-v:refname --list 'v[0-9]*' 2>/dev/null | head -n 1 || true)"
  [[ "$PREV" == "$TAG" ]] && PREV=""
fi

if [[ -n "$PREV" ]]; then
  RANGE="${PREV}..${TAG}"
  RANGE_LABEL="${PREV}...${TAG}"
  COMPARE_URL="https://github.com/${REPO}/compare/${RANGE_LABEL}"
else
  RANGE="${TAG}"
  RANGE_LABEL="${TAG}"
  COMPARE_URL="https://github.com/${REPO}/commits/${TAG}"
fi

# 标签注解第一行作为版本概述（如 "v1.6.0：前端 Vue3 工程化 + 面板版本更新"）。
# 注意：CI 的 checkout 可能把 tag 落成指向 commit 的轻量标签，此时
# %(contents:subject) 会返回提交说明——不能拿它冒充版本概述。只接受真正的
# tag 对象；若是轻量标签，先从 origin 强拉一次注记（本地离线/无远端时静默跳过）。
TAG_OBJTYPE="$(git for-each-ref "refs/tags/${TAG}" --format='%(objecttype)' 2>/dev/null || true)"
if [[ "$TAG_OBJTYPE" != "tag" ]]; then
  if git fetch --force --quiet origin "refs/tags/${TAG}:refs/tags/${TAG}" >/dev/null 2>&1; then
    TAG_OBJTYPE="$(git for-each-ref "refs/tags/${TAG}" --format='%(objecttype)' 2>/dev/null || true)"
  fi
fi
TAG_SUMMARY=""
if [[ "$TAG_OBJTYPE" == "tag" ]]; then
  TAG_SUBJECT="$(git for-each-ref "refs/tags/${TAG}" --format='%(contents:subject)')"
  TAG_SUMMARY="${TAG_SUBJECT#${TAG}：}"
  TAG_SUMMARY="${TAG_SUMMARY#${TAG}:}"
  TAG_SUMMARY="$(printf '%s' "$TAG_SUMMARY" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
  [[ "$TAG_SUMMARY" == "$TAG" ]] && TAG_SUMMARY=""
fi

# cut_rune 按字符（非字节）截断，中文不会被截成半个字。
cut_rune() {
  local S="$1" N="$2"
  if ((${#S} <= N)); then printf '%s' "$S"; else printf '%s…' "${S:0:N}"; fi
}

# join_bullets 把提交正文的要点行提取出来；被硬换行拆断的续行合并回上一条。
join_bullets() {
  local BODY="$1" CUR="" OUT=() LINE
  while IFS= read -r LINE; do
    if [[ "$LINE" =~ ^[[:space:]]*[-*][[:space:]]+ ]]; then
      [[ -n "$CUR" ]] && OUT+=("$CUR")
      CUR="$(printf '%s' "$LINE" | sed -E 's/^[[:space:]]*[-*][[:space:]]+//; s/[[:space:]]+$//')"
    elif [[ -n "$CUR" && -n "${LINE//[[:space:]]/}" ]]; then
      # 续行：正文被硬换行拆断的句子接回去；遇到标题/代码块则结束当前条目
      if [[ "$LINE" =~ ^#|^\`\`\`|^\| ]]; then
        OUT+=("$CUR"); CUR=""
      else
        CUR="$CUR $(printf '%s' "$LINE" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
      fi
    fi
  done <<< "$BODY"
  [[ -n "$CUR" ]] && OUT+=("$CUR")
  printf '%s\n' "${OUT[@]}"
}

declare -a ADDED IMPROVED FIXED MAINTENANCE OTHER

while IFS=$'\x1f' read -r -d $'\x1e' SUBJECT BODY; do
  # git log 在每条记录后加换行，读下一条时 SUBJECT 会带前导空行；只保留首个非空行
  SUBJECT="$(printf '%s' "$SUBJECT" | sed -E '/^[[:space:]]*$/d' | head -n 1)"
  [[ -z "$SUBJECT" ]] && continue
  [[ "$SUBJECT" == Merge\ * ]] && continue

  TYPE="$(printf '%s' "$SUBJECT" | sed -nE 's/^([a-zA-Z]+)(\([^)]*\))?!?: .*/\1/p')"
  SCOPE="$(printf '%s' "$SUBJECT" | sed -nE 's/^[a-zA-Z]+\(([^)]*)\)!?: .*/\1/p')"
  REST="$(printf '%s' "$SUBJECT" | sed -E 's/^[a-zA-Z]+(\([^)]*\))?!?: //')"
  [[ -z "$REST" ]] && REST="$SUBJECT"
  # 提交说明与 tag 概述重复时只保留条目标题，不再重复展开正文要点
  DUP_SUMMARY=0
  [[ -n "$TAG_SUMMARY" && "$REST" == "$TAG_SUMMARY" ]] && DUP_SUMMARY=1

  ENTRY="- ${REST}"
  [[ -n "$SCOPE" ]] && ENTRY="${ENTRY}（${SCOPE}）"

  # 只有规范的 feat/fix/... 提交才展开正文要点；首个版本等无前缀提交的正文
  # 往往是整篇说明，展开后会淹没标题。
  N=0
  if [[ -n "$TYPE" && "$DUP_SUMMARY" -eq 0 ]]; then
    while IFS= read -r LINE; do
      [[ -z "$LINE" ]] && continue
      ((N >= BODY_BULLETS)) && break
      # 正文要点里常混入链接与长代码，跳过链接行，其余按字符截断
      [[ "$LINE" == *"://"* ]] && continue
      ENTRY="${ENTRY}"$'\n'"  - $(cut_rune "$LINE" "$BULLET_MAX")"
      N=$((N + 1))
    done < <(join_bullets "${BODY:-}")
  fi
  case "$TYPE" in
    feat) ADDED+=("$ENTRY") ;;
    fix|revert) FIXED+=("$ENTRY") ;;
    perf|refactor|style) IMPROVED+=("$ENTRY") ;;
    docs|test|build|ci|chore|deps) MAINTENANCE+=("$ENTRY") ;;
    *) OTHER+=("$ENTRY") ;;
  esac
done < <(git log --no-merges --reverse --format='%s%x1f%b%x1e' "$RANGE")

TOTAL=0
PRINTED=0
# 预算按行累计：单条目可能带多条子要点，只在条目间判断会超出总预算。
emit_section() {
  local TITLE="$1"
  shift
  local -a ITEMS=("$@")
  ((${#ITEMS[@]} == 0)) && return
  local HEADER="### ${TITLE}" ITEM LINE N=0 STOP=0
  ((PRINTED)) && printf '\n'
  printf '%s\n' "$HEADER"
  PRINTED=1
  TOTAL=$((TOTAL + ${#HEADER} + 1))
  for ITEM in "${ITEMS[@]}"; do
    if ((N >= PER_SECTION_MAX)); then
      printf -- '- …另有 %d 项\n' "$((${#ITEMS[@]} - N))"
      return
    fi
    # 预算耗尽：后续条目折叠成计数，保证正文不越过预算
    if ((STOP)); then
      N=$((N + 1))
      continue
    fi
    while IFS= read -r LINE; do
      [[ -z "$LINE" ]] && continue
      if ((TOTAL + ${#LINE} + 1 > TOTAL_BUDGET)); then
        STOP=1
        break
      fi
      printf '%s\n' "$LINE"
      TOTAL=$((TOTAL + ${#LINE} + 1))
    done <<< "$ITEM"
    N=$((N + 1))
  done
  if ((STOP)); then
    printf -- '- …另有 %d 项\n' "$((${#ITEMS[@]} - N + 1))"
  fi
  return 0
}

if [[ -n "$TAG_SUMMARY" ]]; then
  printf '%s\n' "$TAG_SUMMARY"
  PRINTED=1
  TOTAL=${#TAG_SUMMARY}
fi

emit_section "新增" "${ADDED[@]}"
emit_section "改进" "${IMPROVED[@]}"
emit_section "修复" "${FIXED[@]}"
emit_section "维护" "${MAINTENANCE[@]}"
emit_section "其它" "${OTHER[@]}"

if ((TOTAL == 0)); then
  printf '本版本为内部维护更新，无面向用户的功能变化。\n'
fi

printf '\n**完整变更**：[%s](%s)\n' "$RANGE_LABEL" "$COMPARE_URL"