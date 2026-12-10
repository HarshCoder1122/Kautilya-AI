import { useState } from "react";
import { Routes, Route, useNavigate, useLocation } from "react-router-dom";
import {
  Robot, Users, Megaphone, Phone, ChartBar, ChatCircleDots, ChartLineUp,
  SpeakerHigh, PlugsConnected, Terminal, List, Microphone, ArrowLeft, Gear, CreditCard
} from "@phosphor-icons/react";
import { ScrollArea } from "@/components/ui/scroll-area";
import { SidebarUserMenu } from "@/components/shared/SidebarUserMenu";
import AgentStudio, { AgentDetailPage } from "@/components/dashboard/AgentStudio";
import UsagePage from "@/components/dashboard/UsagePage";
import LeadManagement from "@/components/dashboard/LeadManagement";
import CampaignDialer from "@/components/dashboard/CampaignDialer";
import CallAnalytics from "@/components/dashboard/CallAnalytics";
import BIAnalytics from "@/components/dashboard/BIAnalytics";
import WidgetPreview from "@/components/dashboard/WidgetPreview";
import TextToSpeechStudio from "@/components/dashboard/TextToSpeechStudio";
import SpeechToTextStudio from "@/components/dashboard/SpeechToTextStudio";
import UserSettings from "@/components/dashboard/UserSettings";
import Integrations from "@/components/dashboard/Integrations";
import DeveloperAPI from "@/components/dashboard/DeveloperAPI";
import Billing from "@/components/dashboard/Billing";

// Grouped so the sidebar reads as a few short lists instead of one long one.
const navSections = [
  {
    label: 'Agents',
    items: [
      { id: 'agents', label: 'Agent Studio', icon: Robot, path: '/dashboard' },
      { id: 'widgets', label: 'Website widget', icon: ChatCircleDots, path: '/dashboard/widgets' },
      { id: 'integrations', label: 'Integrations', icon: PlugsConnected, path: '/dashboard/integrations' },
    ],
  },
  {
    label: 'Customers',
    items: [
      { id: 'leads', label: 'Leads', icon: Users, path: '/dashboard/leads' },
      { id: 'campaigns', label: 'Campaigns', icon: Megaphone, path: '/dashboard/campaigns' },
      { id: 'calls', label: 'Call analytics', icon: Phone, path: '/dashboard/calls' },
    ],
  },
  {
    label: 'Insights',
    items: [
      { id: 'analytics', label: 'BI analytics', icon: ChartBar, path: '/dashboard/analytics' },
      { id: 'usage', label: 'Usage', icon: ChartLineUp, path: '/dashboard/usage' },
    ],
  },
  {
    label: 'Voice',
    items: [
      { id: 'tts', label: 'Text to speech', icon: SpeakerHigh, path: '/dashboard/tts' },
      { id: 'stt', label: 'Speech to text', icon: Microphone, path: '/dashboard/stt' },
    ],
  },
  {
    label: 'Developers',
    items: [
      { id: 'api', label: 'API keys', icon: Terminal, path: '/dashboard/api' },
    ],
  },
];

// Pages reached from the account menu rather than the nav list.
const accountPages = [
  { id: 'settings', label: 'Settings', icon: Gear, path: '/dashboard/settings' },
  { id: 'billing', label: 'Billing & plan', icon: CreditCard, path: '/dashboard/billing' },
];

const allPages = [...navSections.flatMap(s => s.items), ...accountPages];

function findActivePage(pathname) {
  const path = pathname.replace(/\/+$/, '') || '/dashboard';
  if (path.startsWith('/dashboard/agents')) return allPages[0];
  return allPages.find(p => p.path === path) || allPages[0];
}

export default function DashboardPage({ theme, toggleTheme, user }) {
  const navigate = useNavigate();
  const location = useLocation();
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);

  const activeItem = findActivePage(location.pathname);

  const handleNavClick = (path) => {
    navigate(path);
    setMobileSidebarOpen(false);
  };

  return (
    <div className="dashboard-layout" data-testid="dashboard-page">
      {/* Mobile overlay */}
      <div className={`sidebar-overlay ${mobileSidebarOpen ? 'active' : ''}`} onClick={() => setMobileSidebarOpen(false)} />

      {/* Sidebar */}
      <aside className={`dashboard-sidebar ${mobileSidebarOpen ? 'open' : ''}`} data-testid="dashboard-sidebar">
        <div className="h-14 px-3 flex items-center gap-2 shrink-0">
          <img src="/logo.png" alt="" className="w-6 h-6 object-contain ml-1" />
          <span className="text-[15px] font-semibold k-heading tracking-tight text-foreground">Kautilya</span>
          <span className="text-[11px] text-muted-foreground px-1.5 py-0.5 rounded-md bg-accent">Dashboard</span>
        </div>

        <div className="px-2 shrink-0">
          <button
            data-testid="back-to-chat-btn"
            onClick={() => handleNavClick('/')}
            className="w-full h-9 flex items-center gap-2.5 px-2 rounded-lg hover:bg-accent transition-colors text-[13px] text-foreground/85"
          >
            <ArrowLeft className="w-[18px] h-[18px] text-muted-foreground" />
            <span>Back to chat</span>
          </button>
        </div>

        <ScrollArea className="flex-1 mt-3">
          <nav className="px-2 pb-3">
            {navSections.map((section) => (
              <div key={section.label} className="mb-4">
                <div className="px-2.5 pb-1 text-[11px] font-medium text-muted-foreground">{section.label}</div>
                <div className="space-y-px">
                  {section.items.map((item) => {
                    const active = activeItem.id === item.id;
                    return (
                      <button
                        key={item.id}
                        data-testid={`nav-${item.id}`}
                        onClick={() => handleNavClick(item.path)}
                        aria-current={active ? 'page' : undefined}
                        className={`w-full h-8 flex items-center gap-2.5 px-2.5 rounded-lg transition-colors text-[13px] text-left ${
                          active ? 'bg-accent text-foreground font-medium' : 'text-foreground/80 hover:bg-accent/60 hover:text-foreground'
                        }`}
                      >
                        <item.icon className={`w-4 h-4 shrink-0 ${active ? 'text-[var(--k-brand)]' : 'text-muted-foreground'}`} weight={active ? 'duotone' : 'regular'} />
                        <span className="truncate">{item.label}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            ))}
          </nav>
        </ScrollArea>

        <div className="p-2 shrink-0 border-t border-[var(--k-border)]">
          <SidebarUserMenu user={user} theme={theme} toggleTheme={toggleTheme} context="dashboard" />
        </div>
      </aside>

      {/* Content */}
      <div className="dashboard-content" data-testid="dashboard-content">
        {/* Mobile top bar */}
        <div className="md:hidden flex items-center gap-3 px-4 py-3 border-b border-[var(--k-border)] bg-[var(--k-surface)] sticky top-0 z-20">
          <button
            onClick={() => setMobileSidebarOpen(true)}
            className="p-2 rounded-md hover:bg-accent transition-colors"
          >
            <List className="w-5 h-5 text-muted-foreground" />
          </button>
          <span className="text-sm font-semibold k-heading text-foreground">{activeItem.label}</span>
        </div>
        <Routes>
          <Route index element={<AgentStudio />} />
          <Route path="agents/:agentId" element={<AgentDetailPage />} />
          <Route path="leads" element={<LeadManagement />} />
          <Route path="campaigns" element={<CampaignDialer />} />
          <Route path="calls" element={<CallAnalytics />} />
          <Route path="analytics" element={<BIAnalytics />} />
          <Route path="widgets" element={<WidgetPreview />} />
          <Route path="tts" element={<TextToSpeechStudio />} />
          <Route path="stt" element={<SpeechToTextStudio />} />
          <Route path="integrations" element={<Integrations />} />
          <Route path="api" element={<DeveloperAPI />} />
          <Route path="billing" element={<Billing user={user} />} />
          <Route path="usage" element={<UsagePage />} />
          <Route path="settings" element={<UserSettings user={user} />} />
        </Routes>
      </div>
    </div>
  );
}
