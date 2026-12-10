import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from "@/components/ui/dialog";

export const isMac = typeof navigator !== 'undefined'
  && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || '');
export const MOD = isMac ? '⌘' : 'Ctrl';

const SHORTCUTS = [
  { keys: [MOD, 'K'], label: 'Search chats' },
  { keys: [MOD, 'Shift', 'O'], label: 'New chat' },
  { keys: [MOD, 'B'], label: 'Show or hide the sidebar' },
  { keys: ['/'], label: 'Jump to the message box' },
  { keys: ['Enter'], label: 'Send message' },
  { keys: ['Shift', 'Enter'], label: 'New line' },
  { keys: ['Esc'], label: 'Stop the answer being written' },
  { keys: [MOD, '/'], label: 'Show these shortcuts' },
];

export function ShortcutsDialog({ open, onOpenChange }) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-sm" data-testid="shortcuts-dialog">
        <DialogHeader>
          <DialogTitle>Keyboard shortcuts</DialogTitle>
          <DialogDescription>Work faster without leaving the keyboard.</DialogDescription>
        </DialogHeader>
        <ul className="divide-y divide-[var(--k-border)]">
          {SHORTCUTS.map(({ keys, label }) => (
            <li key={label} className="flex items-center justify-between py-2 text-sm">
              <span className="text-foreground/90">{label}</span>
              <span className="flex items-center gap-1">
                {keys.map(k => (
                  <kbd key={k} className="min-w-[1.6rem] px-1.5 py-0.5 rounded border border-[var(--k-border)] bg-accent/60 text-[11px] text-center font-sans text-muted-foreground">
                    {k}
                  </kbd>
                ))}
              </span>
            </li>
          ))}
        </ul>
      </DialogContent>
    </Dialog>
  );
}
