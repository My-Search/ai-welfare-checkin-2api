/** 全站 tooltip（原 CreditTooltip）：事件委托，position:fixed 跟随指针；触屏点按「?」切换。 */
import { onBeforeUnmount, onMounted, ref } from "vue";

export function useTooltip() {
  const el = ref<HTMLDivElement | null>(null);

  function move(x0: number, y0: number): void {
    const node = el.value;
    if (!node) return;
    const pad = 14;
    const rect = node.getBoundingClientRect();
    let x = x0 + pad;
    let y = y0 + pad;
    if (x + rect.width > window.innerWidth - 8) x = x0 - rect.width - pad;
    if (y + rect.height > window.innerHeight - 8) y = y0 - rect.height - pad;
    x = Math.min(Math.max(4, x), Math.max(4, window.innerWidth - rect.width - 4));
    y = Math.min(Math.max(4, y), Math.max(4, window.innerHeight - rect.height - 4));
    node.style.left = `${x}px`;
    node.style.top = `${y}px`;
  }

  function show(target: HTMLElement, ev: PointerEvent | null, anchorRect?: DOMRect): void {
    const node = el.value;
    const text = target.dataset.tip;
    if (!node || !text) return;
    node.textContent = text;
    node.hidden = false;
    const rect = anchorRect || target.getBoundingClientRect();
    move(ev ? ev.clientX : rect.x + rect.width / 2, ev ? ev.clientY : rect.bottom);
  }

  function hide(): void {
    if (el.value) el.value.hidden = true;
  }

  function onOver(ev: PointerEvent): void {
    if (ev.pointerType === "touch") return;
    const target = (ev.target as Element | null)?.closest?.("[data-tip]") as HTMLElement | null;
    if (target) show(target, ev);
  }

  function onMove(ev: PointerEvent): void {
    if (!el.value || el.value.hidden || ev.pointerType === "touch") return;
    move(ev.clientX, ev.clientY);
  }

  function onOut(ev: PointerEvent): void {
    if (ev.pointerType === "touch") return;
    if ((ev.target as Element | null)?.closest?.("[data-tip]")) hide();
  }

  function onClick(ev: PointerEvent): void {
    if (ev.pointerType === undefined || ev.pointerType === "mouse") return;
    const target = (ev.target as Element | null)?.closest?.("[data-tip]") as HTMLElement | null;
    if (!target) { hide(); return; }
    if (el.value && !el.value.hidden) { hide(); return; }
    show(target, null, target.getBoundingClientRect());
  }

  onMounted(() => {
    document.addEventListener("pointerover", onOver);
    document.addEventListener("pointermove", onMove);
    document.addEventListener("pointerout", onOut);
    document.addEventListener("click", onClick);
  });

  onBeforeUnmount(() => {
    document.removeEventListener("pointerover", onOver);
    document.removeEventListener("pointermove", onMove);
    document.removeEventListener("pointerout", onOut);
    document.removeEventListener("click", onClick);
  });

  return { el };
}