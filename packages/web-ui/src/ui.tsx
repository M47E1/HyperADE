export { isMobileClient } from './App';
import { t } from './i18n';
import { Notice, themeAsset } from './uiCore';
export { Notice, themeAsset };
import type { ComponentChildren, JSX } from 'preact';
import { useLayoutEffect, useId, useRef, useState } from 'preact/hooks';
import { ChipIcon, CloseIcon } from './openIcons';

export function PageHeading({ index, title, children }: { index: string; title: string; children?: ComponentChildren }) {
  return <header class="page-heading"><span class="eyebrow">{t('brand')} {index}</span><h1>{title}</h1><p>{children}</p></header>;
}

type DialogPointer = JSX.TargetedMouseEvent<HTMLDialogElement>;
const pressed = new WeakSet<HTMLDialogElement>();

function outside(event: DialogPointer) {
  const { currentTarget: dialog, target, clientX: x, clientY: y } = event;
  if (target !== dialog) return false;
  const rect = dialog.getBoundingClientRect();
  return x < rect.left || x >= rect.right || y < rect.top || y >= rect.bottom;
}

export function backdropDown(event: DialogPointer) {
  pressed.delete(event.currentTarget);
  if (outside(event)) pressed.add(event.currentTarget);
}

export function backdropClick(event: DialogPointer) {
  return pressed.delete(event.currentTarget) && outside(event);
}

export function useDialog(trigger?: Element | null) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    const origin = trigger ?? document.activeElement;
    const field = origin instanceof HTMLTextAreaElement || origin instanceof HTMLInputElement ? origin : null;
    const start = field?.selectionStart, end = field?.selectionEnd, direction = field?.selectionDirection;
    dialog.showModal();
    return () => {
      dialog.close();
      if (!(origin instanceof HTMLElement)) return;
      const restore = () => {
        if (origin.isConnected && document.activeElement !== origin &&
            (document.activeElement === document.body || dialog.contains(document.activeElement))) {
          origin.focus({ preventScroll: true });
        }
        if (field && document.activeElement === field && start != null && end != null &&
            (field.selectionStart !== start || field.selectionEnd !== end)) {
          field.setSelectionRange(start, end, direction ?? undefined);
        }
      };
      restore();
      // Don't undo a keystroke or Ctrl+A if focus already survived teardown.
      requestAnimationFrame(() => { if (document.activeElement !== origin) restore(); });
    };
  }, []);
  return ref;
}

const editableFields = (dialog: HTMLDialogElement) => dialog.querySelectorAll<HTMLInputElement | HTMLTextAreaElement>(
  'input:not([readonly],[type=search],[type=hidden],[type=checkbox],[type=radio]), textarea:not([readonly])');

export function Modal({ title, close, busy = false, dirty, trigger, children }: {
  title: string; close: () => void; busy?: boolean; dirty?: boolean; trigger?: Element | null; children: ComponentChildren;
}) {
  const headingId = useId();
  const ref = useDialog(trigger);
  // Preact sets controlled values (including numeric defaults) without setting defaultValue.
  const initial = useRef<WeakMap<Element, string>>();
  useLayoutEffect(() => {
    if (dirty === undefined) {
      initial.current = new WeakMap(Array.from(editableFields(ref.current!), field => [field, field.value]));
    }
  }, []);
  return <dialog ref={ref} aria-labelledby={headingId} onCancel={event => { event.preventDefault(); if (!busy) close(); }}
    onPointerDown={backdropDown} onClick={event => {
      if (!backdropClick(event) || busy) return;
      const changed = dirty ?? Array.from(editableFields(event.currentTarget)).some(field =>
        field.value !== (initial.current?.get(field) ?? field.defaultValue));
      if (!changed) close();
    }}>
    <header class="row spread dialog-heading">
      <h2 id={headingId}>{title}</h2>
      <button type="button" class="icon-button" aria-label={t('close')} disabled={busy} onClick={close}><CloseIcon/></button>
    </header>
    {children}
  </dialog>;
}

function CustomIcon({ url }: { url: string }) {
  const [failed, setFailed] = useState(false);
  return failed ? <ChipIcon/> : <img alt="" class="node-image" src={url} onError={() => setFailed(true)}/>;
}

export function NodeIcon({ src }: { src?: string }) {
  const url = themeAsset(src);
  return <span class="node-icon">{url ? <CustomIcon key={url} url={url}/> : <ChipIcon/>}</span>;
}
