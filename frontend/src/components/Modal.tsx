import {
  useEffect,
  useRef,
  useState,
  useId,
  type ReactNode,
  type RefObject,
} from "react";
import { useI18n } from "../i18n";

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])';

export function focusableElements(root: HTMLElement): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
    .filter((el) => el.offsetParent !== null || el === document.activeElement);
}

// Stack of open modal ids so Escape only closes the topmost dialog.
const modalStack: string[] = [];

export interface ModalProps {
  title: string;
  subtitle?: string;
  onClose: () => void;
  children: ReactNode;
  /** Wider dialog (760px). */
  wide?: boolean;
  /** Allow Escape to close (default true). */
  closeOnEscape?: boolean;
  /** Allow clicking the backdrop to close (default true). */
  closeOnBackdrop?: boolean;
  /** Element to focus on open instead of the first focusable element. */
  initialFocusRef?: RefObject<HTMLElement | null>;
  /** Dialog role: "dialog" (default) or "alertdialog" (confirmations). */
  role?: "dialog" | "alertdialog";
  /** Extra class for the dialog panel. */
  panelClassName?: string;
  /** Optional id for aria-describedby wiring. */
  describedBy?: string;
}

/**
 * Accessible modal dialog: focus trap (skipping hidden/disabled elements),
 * initial focus, focus restore on close, Escape for the topmost dialog only,
 * aria-modal and aria-labelledby pointing at the heading.
 */
export function Modal({
  title,
  subtitle,
  onClose,
  children,
  wide = false,
  closeOnEscape = true,
  closeOnBackdrop = true,
  initialFocusRef,
  role = "dialog",
  panelClassName,
  describedBy,
}: ModalProps) {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const titleId = useId();
  const instanceId = useId();
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    modalStack.push(instanceId);
    const previous = document.activeElement as HTMLElement | null;
    const root = dialogRef.current;
    if (root) {
      const target = initialFocusRef?.current ?? focusableElements(root)[0] ?? root;
      window.requestAnimationFrame(() => {
        if (root.isConnected) target.focus();
      });
    }
    const onDocKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || !closeOnEscape) return;
      if (event.isComposing || event.keyCode === 229) return;
      if (modalStack[modalStack.length - 1] !== instanceId) return;
      event.preventDefault();
      event.stopPropagation();
      onCloseRef.current();
    };
    document.addEventListener("keydown", onDocKeyDown, true);
    return () => {
      document.removeEventListener("keydown", onDocKeyDown, true);
      const idx = modalStack.lastIndexOf(instanceId);
      if (idx >= 0) modalStack.splice(idx, 1);
      if (previous && previous.isConnected) previous.focus();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instanceId, closeOnEscape]);

  return (
    <div
      className="modal-backdrop"
      onMouseDown={(e) => {
        if (closeOnBackdrop && e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        tabIndex={-1}
        className={`modal ${wide ? "wide" : ""} ${panelClassName || ""}`.trim()}
        role={role}
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={describedBy}
        onKeyDown={(event) => {
          if (event.key !== "Tab") return;
          const items = focusableElements(event.currentTarget);
          if (items.length === 0) {
            event.preventDefault();
            event.currentTarget.focus();
            return;
          }
          const firstEl = items[0];
          const lastEl = items[items.length - 1];
          const active = document.activeElement as HTMLElement | null;
          if (!active || !items.includes(active)) {
            event.preventDefault();
            (event.shiftKey ? lastEl : firstEl).focus();
            return;
          }
          if (event.shiftKey && active === firstEl) {
            event.preventDefault();
            lastEl.focus();
          } else if (!event.shiftKey && active === lastEl) {
            event.preventDefault();
            firstEl.focus();
          }
        }}
      >
        <div className="modal-head">
          <div>
            <h2 id={titleId}>{title}</h2>
            {subtitle && <p className="muted small">{subtitle}</p>}
          </div>
          <button type="button" className="icon-btn" aria-label={t("modal.close")} onClick={onClose}>
            ×
          </button>
        </div>
        <div className="modal-body">{children}</div>
      </div>
    </div>
  );
}

export interface ConfirmDialogProps {
  title: string;
  message: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

/**
 * Accessible confirmation replacement for window.confirm.  Cancel receives
 * initial focus and Enter never auto-confirms (the confirm button must be
 * focused explicitly), which is the safe default for destructive actions.
 */
export function ConfirmDialog({
  title,
  message,
  confirmLabel,
  cancelLabel,
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const { t } = useI18n();
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  return (
    <Modal
      title={title}
      onClose={() => { if (!busy) onCancel(); }}
      role="alertdialog"
      initialFocusRef={cancelRef}
      closeOnBackdrop={!danger}
    >
      <div className="confirm-dialog">
        <div className="confirm-message">{message}</div>
        <div className="modal-actions">
          <button ref={cancelRef} type="button" className="btn ghost" disabled={busy} onClick={onCancel}>
            {cancelLabel ?? t("modal.cancel")}
          </button>
          <button
            type="button"
            className={`btn ${danger ? "danger" : "primary"}`}
            disabled={busy}
            onClick={onConfirm}
          >
            {confirmLabel ?? t("modal.confirm")}
          </button>
        </div>
      </div>
    </Modal>
  );
}

export interface PromptDialogProps {
  title: string;
  label: string;
  initialValue?: string;
  placeholder?: string;
  submitLabel?: string;
  busy?: boolean;
  onSubmit: (value: string) => void;
  onCancel: () => void;
}

/** Accessible replacement for window.prompt: labeled input, Enter submits. */
export function PromptDialog({
  title,
  label,
  initialValue = "",
  placeholder,
  submitLabel,
  busy = false,
  onSubmit,
  onCancel,
}: PromptDialogProps) {
  const { t } = useI18n();
  const [value, setValue] = useState(initialValue);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const inputId = useId();
  return (
    <Modal
      title={title}
      onClose={() => { if (!busy) onCancel(); }}
      initialFocusRef={inputRef}
    >
      <form
        className="modal-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (!busy) onSubmit(value);
        }}
      >
        <label className="field" htmlFor={inputId}>
          <span>{label}</span>
          <input
            id={inputId}
            ref={inputRef}
            value={value}
            placeholder={placeholder}
            onChange={(e) => setValue(e.target.value)}
          />
        </label>
        <div className="modal-actions">
          <button type="button" className="btn ghost" disabled={busy} onClick={onCancel}>
            {t("modal.cancel")}
          </button>
          <button type="submit" className="btn primary" disabled={busy}>
            {submitLabel ?? t("modal.save")}
          </button>
        </div>
      </form>
    </Modal>
  );
}

/**
 * Focus trap hook for custom dialogs outside this module: traps Tab inside
 * *rootRef* while *active*, and restores focus to the previously focused
 * element when deactivated/unmounted.  Escape is handled by the dialog's own
 * listener unless *onEscape* is supplied here.
 */
export function useFocusTrap(
  rootRef: RefObject<HTMLElement | null>,
  active: boolean,
  onEscape?: () => void,
) {
  const escapeRef = useRef(onEscape);
  escapeRef.current = onEscape;
  useEffect(() => {
    if (!active) return;
    const previous = document.activeElement as HTMLElement | null;
    const root = rootRef.current;
    if (!root) return;
    const first = focusableElements(root)[0];
    (first ?? root).focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape" && escapeRef.current) {
        event.stopPropagation();
        escapeRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusableElements(root);
      if (items.length === 0) {
        event.preventDefault();
        root.focus();
        return;
      }
      const firstEl = items[0];
      const lastEl = items[items.length - 1];
      const active = document.activeElement as HTMLElement | null;
      // Focus may sit on the dialog root (tabIndex=-1) or outside the
      // focusable list: wrap to the first/last focusable instead of letting
      // Tab escape into the underlying application.
      if (!active || !items.includes(active)) {
        event.preventDefault();
        (event.shiftKey ? lastEl : firstEl).focus();
        return;
      }
      if (event.shiftKey && active === firstEl) {
        event.preventDefault();
        lastEl.focus();
      } else if (!event.shiftKey && active === lastEl) {
        event.preventDefault();
        firstEl.focus();
      }
    };
    root.addEventListener("keydown", onKeyDown);
    return () => {
      root.removeEventListener("keydown", onKeyDown);
      if (previous && previous.isConnected) previous.focus();
    };
  }, [active, rootRef]);
}
