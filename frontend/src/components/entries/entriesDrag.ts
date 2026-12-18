/** 聚合路由拖拽共享状态：入口泳道排序 / 成员排序 / 模型库标签拖入。 */
import { reactive } from "vue";

export const entryDrag = reactive({
  entryId: "",
  memberId: "",
  ref: "",
});

export function clearEntryDrag(): void {
  entryDrag.entryId = "";
  entryDrag.memberId = "";
  entryDrag.ref = "";
}