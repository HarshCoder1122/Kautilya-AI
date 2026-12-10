import { useNavigate } from "react-router-dom";
import { CaretUpDown, Gear, SignOut, Sun, Moon, Keyboard, SquaresFour, ChatCircle, CreditCard } from "@phosphor-icons/react";
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { logout } from "../../lib/firebase";

function initialsOf(user) {
  const source = (user?.displayName || user?.email || 'U').trim();
  const parts = source.split(/[\s@._-]+/).filter(Boolean);
  const letters = parts.length > 1 ? parts[0][0] + parts[1][0] : source.slice(0, 2);
  return letters.toUpperCase();
}

export function UserAvatar({ user, size = 28 }) {
  if (user?.photoURL) {
    return <img src={user.photoURL} alt="" referrerPolicy="no-referrer" className="rounded-full shrink-0 object-cover" style={{ width: size, height: size }} />;
  }
  return (
    <span
      className="rounded-full shrink-0 inline-flex items-center justify-center bg-[var(--k-brand)] text-white font-semibold"
      style={{ width: size, height: size, fontSize: Math.round(size * 0.4) }}
    >
      {initialsOf(user)}
    </span>
  );
}

// The account button at the foot of a sidebar. `compact` renders just the
// avatar, for the collapsed icon rail. `context` decides whether the menu
// links to the dashboard (from chat) or back to chat (from the dashboard).
export function SidebarUserMenu({ user, theme, toggleTheme, compact = false, context = 'chat', onShowShortcuts }) {
  const navigate = useNavigate();
  const name = user?.displayName || (user?.email ? user.email.split('@')[0] : 'User');

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          data-testid="user-menu-btn"
          title={compact ? name : undefined}
          aria-label="Account menu"
          className={compact
            ? "p-1 rounded-lg hover:bg-accent transition-colors"
            : "w-full flex items-center gap-2.5 px-2 py-2 rounded-lg hover:bg-accent transition-colors text-left data-[state=open]:bg-accent"}
        >
          <UserAvatar user={user} />
          {!compact && (
            <>
              <span className="flex-1 min-w-0">
                <span className="block text-[13px] font-medium text-foreground truncate">{name}</span>
                {user?.email && <span className="block text-[11px] text-muted-foreground truncate">{user.email}</span>}
              </span>
              <CaretUpDown className="w-3.5 h-3.5 text-muted-foreground shrink-0" />
            </>
          )}
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent side={compact ? 'right' : 'top'} align={compact ? 'end' : 'start'} className="w-60">
        {user?.email && (
          <DropdownMenuLabel className="text-xs font-normal text-muted-foreground truncate">{user.email}</DropdownMenuLabel>
        )}
        {context === 'chat' ? (
          <DropdownMenuItem data-testid="menu-dashboard" onSelect={() => navigate('/dashboard')}>
            <SquaresFour className="w-4 h-4 mr-2" /> Dashboard
          </DropdownMenuItem>
        ) : (
          <DropdownMenuItem data-testid="menu-back-to-chat" onSelect={() => navigate('/')}>
            <ChatCircle className="w-4 h-4 mr-2" /> Back to chat
          </DropdownMenuItem>
        )}
        <DropdownMenuItem data-testid="menu-settings" onSelect={() => navigate('/dashboard/settings')}>
          <Gear className="w-4 h-4 mr-2" /> Settings
        </DropdownMenuItem>
        <DropdownMenuItem data-testid="menu-billing" onSelect={() => navigate('/dashboard/billing')}>
          <CreditCard className="w-4 h-4 mr-2" /> Billing &amp; plan
        </DropdownMenuItem>
        {onShowShortcuts && (
          <DropdownMenuItem data-testid="menu-shortcuts" onSelect={onShowShortcuts}>
            <Keyboard className="w-4 h-4 mr-2" /> Keyboard shortcuts
          </DropdownMenuItem>
        )}
        {toggleTheme && (
          <DropdownMenuItem data-testid="menu-theme" onSelect={(e) => { e.preventDefault(); toggleTheme(); }}>
            {theme === 'dark'
              ? <><Sun className="w-4 h-4 mr-2" /> Light mode</>
              : <><Moon className="w-4 h-4 mr-2" /> Dark mode</>}
          </DropdownMenuItem>
        )}
        <DropdownMenuSeparator />
        <DropdownMenuItem data-testid="menu-sign-out" onSelect={() => logout()} className="text-rose-500 focus:text-rose-500">
          <SignOut className="w-4 h-4 mr-2" /> Sign out
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
