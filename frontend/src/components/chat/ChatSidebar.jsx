import { useState, useRef, useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { Plus, MagnifyingGlass, SidebarSimple, SquaresFour, DotsThree, PushPin, PushPinSlash, PencilSimple, Trash, X } from "@phosphor-icons/react";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogFooter,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogAction,
  AlertDialogCancel,
} from "@/components/ui/alert-dialog";
import { SidebarUserMenu } from "@/components/shared/SidebarUserMenu";

const convId = (c) => c.session_id || c.id;
const convTitle = (c) => c.title || c.preview || 'Untitled';
const convTime = (c) => {
  const t = c.last_updated ? Date.parse(c.last_updated) : NaN;
  return Number.isNaN(t) ? 0 : t;
};

// Matches the 768px breakpoint the layout CSS uses for the overlay sidebar.
function useIsDesktop() {
  const query = '(min-width: 769px)';
  const [isDesktop, setIsDesktop] = useState(() =>
    typeof window === 'undefined' || !window.matchMedia ? true : window.matchMedia(query).matches);
  useEffect(() => {
    if (!window.matchMedia) return undefined;
    const mq = window.matchMedia(query);
    const onChange = () => setIsDesktop(mq.matches);
    onChange();
    mq.addEventListener?.('change', onChange);
    return () => mq.removeEventListener?.('change', onChange);
  }, []);
  return isDesktop;
}

function NavButton({ icon, label, onClick, hint, testId, compact = false, highlight = false }) {
  return (
    <button
      data-testid={testId}
      onClick={onClick}
      title={compact ? label : undefined}
      aria-label={label}
      className={compact
        ? "w-9 h-9 flex items-center justify-center rounded-lg hover:bg-accent transition-colors text-muted-foreground hover:text-foreground"
        : `w-full h-9 flex items-center gap-2.5 px-2 rounded-lg hover:bg-accent transition-colors text-[13px] ${highlight ? 'text-foreground font-medium' : 'text-foreground/85'}`}
    >
      {icon}
      {!compact && <span className="flex-1 text-left truncate">{label}</span>}
      {!compact && hint && (
        <kbd className="text-[10px] text-muted-foreground font-sans opacity-0 group-hover/sidebar:opacity-100 transition-opacity">{hint}</kbd>
      )}
    </button>
  );
}

const NewChatIcon = ({ size = 'w-6 h-6' }) => (
  <span className={`${size} rounded-full bg-[var(--k-brand)] text-white inline-flex items-center justify-center shrink-0`}>
    <Plus className="w-3.5 h-3.5" weight="bold" />
  </span>
);

function RenameInput({ initial, onSubmit, onCancel }) {
  const [value, setValue] = useState(initial);
  const inputRef = useRef(null);
  const doneRef = useRef(false);

  useEffect(() => {
    inputRef.current?.focus();
    inputRef.current?.select();
  }, []);

  const finish = (save) => {
    if (doneRef.current) return;
    doneRef.current = true;
    const next = value.trim();
    if (save && next && next !== initial) onSubmit(next);
    else onCancel();
  };

  return (
    <input
      ref={inputRef}
      data-testid="rename-conversation-input"
      value={value}
      maxLength={80}
      onChange={(e) => setValue(e.target.value)}
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => {
        e.stopPropagation();
        if (e.key === 'Enter') { e.preventDefault(); finish(true); }
        if (e.key === 'Escape') { e.preventDefault(); finish(false); }
      }}
      onBlur={() => finish(true)}
      className="w-full h-7 text-[13px] bg-background border border-[var(--k-brand)] rounded-md px-2 text-foreground focus:outline-none"
    />
  );
}

function ConversationRow({ conv, selected, renaming, onOpen, onStartRename, onRename, onCancelRename, onTogglePin, onRequestDelete }) {
  const id = convId(conv);
  // Rename starts once the menu has closed, so the menu can't pull focus back
  // to its trigger and blur (and close) the freshly opened input.
  const renameRequested = useRef(false);

  if (renaming) {
    return (
      <div className="px-1 py-1">
        <RenameInput initial={convTitle(conv)} onSubmit={(t) => onRename(id, t)} onCancel={onCancelRename} />
      </div>
    );
  }

  return (
    <div
      role="button"
      tabIndex={0}
      data-testid={`conversation-${id}`}
      onClick={() => onOpen(id)}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onOpen(id); }
      }}
      title={convTitle(conv)}
      className={`group/row relative h-8 flex items-center pl-2.5 pr-8 rounded-lg cursor-pointer text-[13px] transition-colors focus:outline-none focus-visible:ring-1 focus-visible:ring-[var(--k-brand)] ${
        selected ? 'bg-accent text-foreground font-medium' : 'text-foreground/80 hover:bg-accent/60 hover:text-foreground'
      }`}
    >
      <span className="truncate">{convTitle(conv)}</span>
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger asChild>
          <button
            data-testid={`conversation-menu-${id}`}
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => e.stopPropagation()}
            aria-label="Chat options"
            className="absolute right-1 top-1/2 -translate-y-1/2 p-1 rounded-md text-muted-foreground hover:text-foreground transition-opacity md:opacity-0 md:group-hover/row:opacity-100 md:group-focus-within/row:opacity-100 data-[state=open]:opacity-100"
          >
            <DotsThree className="w-4 h-4" weight="bold" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="start"
          className="w-40"
          onClick={(e) => e.stopPropagation()}
          onCloseAutoFocus={(e) => {
            if (renameRequested.current) {
              e.preventDefault();
              renameRequested.current = false;
              onStartRename(id);
            }
          }}
        >
          <DropdownMenuItem data-testid="pin-conversation" onSelect={() => onTogglePin(id, !conv.pinned)}>
            {conv.pinned
              ? <><PushPinSlash className="w-4 h-4 mr-2" /> Unpin</>
              : <><PushPin className="w-4 h-4 mr-2" /> Pin</>}
          </DropdownMenuItem>
          <DropdownMenuItem data-testid="rename-conversation" onSelect={() => { renameRequested.current = true; }}>
            <PencilSimple className="w-4 h-4 mr-2" /> Rename
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuItem
            data-testid="delete-conversation"
            onSelect={() => onRequestDelete({ id, title: convTitle(conv) })}
            className="text-rose-500 focus:text-rose-500"
          >
            <Trash className="w-4 h-4 mr-2" /> Delete
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}

export function ChatSidebar({
  selectedConversation, onSelectConversation, collapsed = false, onToggleCollapse, theme, toggleTheme, user,
  isOpen, onClose, conversations = [], loading = false, onLoadMore, hasMore = false, loadingMore = false,
  onRenameConversation, onTogglePin, onDeleteConversation, onShowShortcuts, searchSignal = 0, shortcutHint = 'Ctrl K',
}) {
  const navigate = useNavigate();
  const isDesktop = useIsDesktop();
  const rail = collapsed && isDesktop;
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [renamingId, setRenamingId] = useState(null);
  const [pendingDelete, setPendingDelete] = useState(null);
  const searchInputRef = useRef(null);

  // Ctrl/Cmd+K (handled by ChatPage) bumps searchSignal: open and focus search.
  useEffect(() => {
    if (!searchSignal) return;
    setSearchOpen(true);
    requestAnimationFrame(() => searchInputRef.current?.focus());
  }, [searchSignal]);

  // The input only exists once the expanded sidebar has rendered it.
  useEffect(() => {
    if (searchOpen && !rail) searchInputRef.current?.focus();
  }, [searchOpen, rail]);

  const closeSearch = () => { setSearchQuery(''); setSearchOpen(false); };

  const q = searchQuery.trim().toLowerCase();
  const results = q
    ? conversations.filter(c => `${c.title || ''} ${c.preview || ''}`.toLowerCase().includes(q))
    : null;
  const pinned = conversations.filter(c => c.pinned).sort((a, b) => convTime(b) - convTime(a));
  const recents = conversations.filter(c => !c.pinned);

  const handleNewChat = () => {
    closeSearch();
    onSelectConversation(null);
    onClose?.();
  };

  const openConversation = (id) => {
    onSelectConversation(id);
    onClose?.();
  };

  const handleCollapse = () => {
    if (isDesktop) onToggleCollapse?.();
    else onClose?.();
  };

  const rowProps = (conv) => ({
    conv,
    selected: selectedConversation === convId(conv),
    renaming: renamingId === convId(conv),
    onOpen: openConversation,
    onStartRename: setRenamingId,
    onRename: (id, title) => { setRenamingId(null); onRenameConversation?.(id, title); },
    onCancelRename: () => setRenamingId(null),
    onTogglePin: (id, next) => onTogglePin?.(id, next),
    onRequestDelete: setPendingDelete,
  });

  const section = (label, list, testId) => (
    <div className="mb-4" data-testid={testId}>
      <div className="px-2.5 pb-1 text-[11px] font-medium text-muted-foreground">{label}</div>
      <div className="space-y-px">
        {list.map(conv => <ConversationRow key={convId(conv)} {...rowProps(conv)} />)}
      </div>
    </div>
  );

  if (rail) {
    return (
      <aside className="chat-sidebar chat-sidebar--rail" data-testid="chat-sidebar">
        <div className="flex flex-col items-center gap-1 py-3">
          <button
            data-testid="collapse-sidebar-btn"
            onClick={handleCollapse}
            title="Open sidebar"
            aria-label="Open sidebar"
            className="w-9 h-9 flex items-center justify-center rounded-lg hover:bg-accent transition-colors text-muted-foreground hover:text-foreground"
          >
            <SidebarSimple className="w-[18px] h-[18px]" />
          </button>
          <button
            data-testid="new-chat-btn"
            onClick={handleNewChat}
            title="New chat"
            aria-label="New chat"
            className="w-9 h-9 flex items-center justify-center rounded-lg hover:bg-accent transition-colors"
          >
            <NewChatIcon size="w-7 h-7" />
          </button>
          <NavButton compact testId="search-chats-btn" label="Search chats" icon={<MagnifyingGlass className="w-[18px] h-[18px]" />}
            onClick={() => { onToggleCollapse?.(); setSearchOpen(true); }} />
          <NavButton compact testId="go-to-dashboard-btn" label="Dashboard" icon={<SquaresFour className="w-[18px] h-[18px]" />}
            onClick={() => navigate('/dashboard')} />
        </div>
        <div className="mt-auto flex justify-center pb-3">
          <SidebarUserMenu compact user={user} theme={theme} toggleTheme={toggleTheme} onShowShortcuts={onShowShortcuts} />
        </div>
      </aside>
    );
  }

  return (
    <>
      <div className={`sidebar-overlay ${isOpen ? 'active' : ''}`} onClick={onClose} />
      <aside className={`chat-sidebar group/sidebar ${isOpen ? 'open' : ''}`} data-testid="chat-sidebar">
        {/* Brand + collapse */}
        <div className="h-14 px-3 flex items-center justify-between shrink-0">
          <button onClick={handleNewChat} className="flex items-center gap-2 px-1 rounded-md" aria-label="Kautilya AI home">
            <img src="/logo.png" alt="" className="w-6 h-6 object-contain" />
            <span className="text-[15px] font-semibold k-heading tracking-tight text-foreground">Kautilya</span>
          </button>
          <button
            data-testid="collapse-sidebar-btn"
            onClick={handleCollapse}
            title="Close sidebar"
            aria-label="Close sidebar"
            className="w-8 h-8 flex items-center justify-center rounded-lg hover:bg-accent transition-colors text-muted-foreground hover:text-foreground"
          >
            <SidebarSimple className="w-[18px] h-[18px]" />
          </button>
        </div>

        {/* Primary actions */}
        <nav className="px-2 space-y-px shrink-0">
          <button
            data-testid="new-chat-btn"
            onClick={handleNewChat}
            className="w-full h-9 flex items-center gap-2.5 px-1.5 rounded-lg hover:bg-accent transition-colors text-[13px] font-medium text-foreground"
          >
            <NewChatIcon />
            <span>New chat</span>
          </button>
          {searchOpen ? (
            <div className="relative h-9 flex items-center">
              <MagnifyingGlass className="absolute left-2.5 w-4 h-4 text-muted-foreground" />
              <input
                ref={searchInputRef}
                data-testid="search-conversations-input"
                type="text"
                placeholder="Search chats"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Escape') { e.preventDefault(); closeSearch(); } }}
                className="w-full h-9 pl-8 pr-8 text-[13px] bg-accent/60 rounded-lg focus:outline-none focus:ring-1 focus:ring-[var(--k-brand)] text-foreground placeholder:text-muted-foreground"
              />
              <button onClick={closeSearch} aria-label="Close search" className="absolute right-1.5 p-1 rounded text-muted-foreground hover:text-foreground">
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          ) : (
            <NavButton testId="search-chats-btn" label="Search chats" hint={shortcutHint}
              icon={<MagnifyingGlass className="w-[18px] h-[18px] ml-[3px] mr-[3px] text-muted-foreground" />}
              onClick={() => setSearchOpen(true)} />
          )}
          <NavButton testId="go-to-dashboard-btn" label="Dashboard"
            icon={<SquaresFour className="w-[18px] h-[18px] ml-[3px] mr-[3px] text-muted-foreground" />}
            onClick={() => navigate('/dashboard')} />
        </nav>

        {/* Chats */}
        <ScrollArea className="flex-1 mt-4">
          <div className="px-2 pb-3">
            {loading ? (
              <div className="px-2.5 py-2 text-xs text-muted-foreground">Loading chats…</div>
            ) : results ? (
              results.length
                ? section(`Results (${results.length})`, results, 'sidebar-section-results')
                : <div className="px-2.5 py-2 text-xs text-muted-foreground">No chats match “{searchQuery.trim()}”</div>
            ) : conversations.length === 0 ? (
              <div className="px-2.5 py-2 text-xs text-muted-foreground">Your chats will show up here.</div>
            ) : (
              <>
                {pinned.length > 0 && section('Pinned', pinned, 'sidebar-section-pinned')}
                {recents.length > 0 && section('Recents', recents, 'sidebar-section-recents')}
              </>
            )}

            {/* Load older chats — pages back through the full history so chats
                beyond the first page aren't lost. Hidden while searching. */}
            {!loading && hasMore && !results && (
              <button
                data-testid="load-older-chats-btn"
                onClick={onLoadMore}
                disabled={loadingMore}
                className="w-full h-8 px-2.5 rounded-lg text-left text-xs text-muted-foreground hover:bg-accent/60 hover:text-foreground transition-colors disabled:opacity-50"
              >
                {loadingMore ? 'Loading…' : 'Load older chats'}
              </button>
            )}
          </div>
        </ScrollArea>

        {/* Account */}
        <div className="p-2 shrink-0 border-t border-[var(--k-border)]">
          <SidebarUserMenu user={user} theme={theme} toggleTheme={toggleTheme} onShowShortcuts={onShowShortcuts} />
        </div>
      </aside>

      <AlertDialog open={!!pendingDelete} onOpenChange={(open) => { if (!open) setPendingDelete(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete this chat?</AlertDialogTitle>
            <AlertDialogDescription>
              “{pendingDelete?.title}” and all of its messages will be permanently deleted, and any public
              share link for it will stop working. This can't be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              data-testid="confirm-delete-conversation"
              onClick={() => { const target = pendingDelete; setPendingDelete(null); if (target) onDeleteConversation?.(target.id); }}
              className="bg-rose-600 hover:bg-rose-700 text-white"
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
