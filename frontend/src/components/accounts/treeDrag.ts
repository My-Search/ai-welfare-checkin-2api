/** 账号树拖拽共享状态：跨递归节点同步"正在拖动 / 悬停目标 / 落点位置"。 */
import { reactive } from "vue";

export interface TreeActionPayload {
  op: string;
  id?: string;
  type?: string;
  platform?: string;
  enabled?: boolean;
  from?: string;
  to?: string;
  after?: boolean;
  dragType?: string;
  targetId?: string;
}

export type TreeDragType = "" | "platform" | "group" | "account";
export type TreeDropPos = "" | "drop-before" | "drop-after";

export const treeDrag = reactive({
  active: false,
  type: "" as TreeDragType,
  /** 平台拖拽时是 platform 键，其余是节点 id */
  id: "",
  platform: "",
  /** 源行标识：`p:<platform>` 或 `n:<id>` */
  srcKey: "",
  /** 当前悬停行标识 */
  overKey: "",
  dropPos: "" as TreeDropPos,
});

export function rowKeyOf(node: { type?: string; id?: string; platform?: string }): string {
  if (node.type === "platform") return `p:${node.platform || ""}`;
  return `n:${node.id || ""}`;
}

export function resetTreeDrag(): void {
  treeDrag.active = false;
  treeDrag.type = "";
  treeDrag.id = "";
  treeDrag.platform = "";
  treeDrag.srcKey = "";
  treeDrag.overKey = "";
  treeDrag.dropPos = "";
}