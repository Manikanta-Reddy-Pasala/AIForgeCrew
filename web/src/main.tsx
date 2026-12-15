import React, { useEffect, useState, Suspense, lazy } from 'react';
import { createRoot } from 'react-dom/client';
import {
  BrowserRouter, Routes, Route, NavLink, Navigate, useLocation, matchPath,
} from 'react-router-dom';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { Toaster } from 'sonner';
import './styles.css';
import { Icon } from './icons';
import { ErrorBoundary } from './ErrorBoundary';
import LlmMeter from './components/LlmMeter';
import { actionsApi } from './api/actions';

// Lazy-load every view so the main bundle stays small and pages load instantly.
const Home         = lazy(() => import('./views/Home'));
const Tickets      = lazy(() => import('./views/Tickets'));
const Jobs         = lazy(() => import('./views/Jobs'));
const TicketDetail = lazy(() => import('./views/TicketDetail'));
const Agents       = lazy(() => import('./views/Agents'));
const Logs         = lazy(() => import('./views/Logs'));
const Memory       = lazy(() => import('./views/Memory'));
const Chat         = lazy(() => import('./views/Chat'));
const Projects     = lazy(() => import('./views/Projects'));
const ProjectChat  = lazy(() => import('./views/Projects').then(m => ({ default: m.ProjectChat })));
const Library      = lazy(() => import('./views/Library'));
const Tools        = lazy(() => import('./views/Tools'));
const Trace        = lazy(() => import('./views/Trace'));
const LlmTrace     = lazy(() => import('./views/LlmTrace'));
const WorkflowGraph = lazy(() => import('./views/WorkflowGraph'));
const Perf          = lazy(() => import('./views/Perf'));
const Actions       = lazy(() => import('./views/Actions'));

function RouteFallback() {
  return (
    <div style={{ padding: 24 }}>
      <div className="skeleton" style={{ width: 200, height: 24, marginBottom: 12 }} />
      <div className="skeleton" style={{ width: '100%', height: 120 }} />
    </div>
  );
}

const qc = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 15_000,
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});

type NavItem = {
  to: string;
  label: string;
  icon: keyof typeof Icon;
  end?: boolean;
  /** live count shown as a red badge (Actions: unread waiting items) */
  badge?: 'actions';
};

const NAV: { group: string; items: NavItem[] }[] = [
  {
    group: 'Operate',
    items: [
      { to: '/actions',   label: 'Actions',    icon: 'Inbox', badge: 'actions' },
      { to: '/tickets',   label: 'Tickets',    icon: 'Tickets' },
      { to: '/jobs',      label: 'Jobs',       icon: 'Refresh' },
      { to: '/projects',  label: 'Projects',   icon: 'Folder' },
      { to: '/chat',      label: 'Chat',       icon: 'Chat' },
      { to: '/',          label: 'Settings',   icon: 'Settings', end: true },
    ],
  },
  {
    group: 'Reason',
    items: [
      { to: '/tools',     label: 'MCP Tools',  icon: 'Mcp' },
      { to: '/memory',    label: 'Memory',     icon: 'Memory' },
      { to: '/skills',    label: 'Skills',     icon: 'Skill' },
      { to: '/workflows', label: 'Workflows',  icon: 'Workflow' },
      { to: '/rules',     label: 'Rules',      icon: 'Rules' },
    ],
  },
  {
    group: 'Observe',
    items: [
      { to: '/agents',   label: 'Agents',        icon: 'Agents' },
      { to: '/workflow', label: 'Orchestration', icon: 'Orchestration' },
      { to: '/perf',     label: 'Perf',          icon: 'Gauge' },
      { to: '/logs',     label: 'Live logs',     icon: 'Logs' },
    ],
  },
];

const TITLE_MAP: Record<string, string> = {
  '/':           'Home',
  '/actions':    'Actions',
  '/tickets':    'Tickets',
  '/jobs':       'Scheduled Jobs',
  '/projects':   'Projects',
  '/chat':       'Chat',
  '/tools':      'MCP Tools',
  '/memory':     'Memory',
  '/skills':     'Skills',
  '/workflows':  'Workflows',
  '/rules':      'Rules',
  '/agents':     'Agents',
  '/workflow':   'Orchestration',
  '/perf':       'Perf',
  '/logs':       'Live logs',
};

function useTitle(pathname: string): string {
  if (matchPath('/tickets/:id', pathname)) return 'Ticket';
  if (matchPath('/projects/:name', pathname)) return 'Project chat';
  if (matchPath('/logs/:role', pathname)) return 'Live logs';
  return TITLE_MAP[pathname] || 'AIForge';
}

type Theme = 'light' | 'dark';
const THEME_KEY = 'aiforge.theme';

/** Reads the current theme (set on <html> before first paint by index.html)
 *  and exposes a toggle that persists the choice to localStorage. */
function useTheme(): [Theme, () => void] {
  const [theme, setTheme] = useState<Theme>(() =>
    document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light',
  );

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem(THEME_KEY, theme); } catch { /* storage disabled */ }
  }, [theme]);

  const toggle = () => setTheme(t => (t === 'dark' ? 'light' : 'dark'));
  return [theme, toggle];
}

function ThemeToggle() {
  const [theme, toggle] = useTheme();
  const dark = theme === 'dark';
  return (
    <button type="button"
      className="icon"
      onClick={toggle}
      title={dark ? 'Switch to light theme' : 'Switch to dark theme'}
      aria-label={dark ? 'Switch to light theme' : 'Switch to dark theme'}
    >
      {dark ? <Icon.Sun size={16} /> : <Icon.Moon size={16} />}
    </button>
  );
}

function TopBar({ onToggleSidebar, collapsed }: Readonly<{ onToggleSidebar: () => void; collapsed?: boolean }>) {
  const loc = useLocation();
  const title = useTitle(loc.pathname);
  const tip = collapsed ? 'Show sidebar' : 'Hide sidebar';

  return (
    <div className="topbar">
      <button type="button" className="icon" onClick={onToggleSidebar} title={tip} aria-label={tip}>
        <Icon.PanelLeft size={16} />
      </button>
      <div>
        <div className="topbar-title">{title}</div>
      </div>
      <div className="topbar-spacer" />
      <LlmMeter />
      <ThemeToggle />
    </div>
  );
}

/** Unread "Waiting on you" items, polled every minute for the sidebar badge. */
function useActionsBadge(): number {
  const { data } = useQuery({
    queryKey: ['actions', 'counts'],
    queryFn: actionsApi.counts,
    refetchInterval: 60_000,
    retry: false,
  });
  return data?.waiting?.unread ?? 0;
}

function Sidebar() {
  const actionsUnread = useActionsBadge();
  return (
    <aside className="sidebar">
      <div className="brand">
        <div className="brand-mark">AF</div>
        <div className="brand-text">AIForge</div>
      </div>
      {NAV.map(g => (
        <div key={g.group} className="nav-group">
          <div className="nav-group-label">{g.group}</div>
          {g.items.map(it => {
            const I = Icon[it.icon];
            return (
              <NavLink
                key={it.to}
                to={it.to}
                end={it.end}
                className={({ isActive }) =>
                  'nav-link' + (isActive ? ' active' : '')
                }
              >
                <span className="nav-icon"><I size={16} /></span>
                <span className="nav-link-label">{it.label}</span>
                {it.badge === 'actions' && actionsUnread > 0 && (
                  <span className="nav-badge" title={`${actionsUnread} unread waiting on you`}>
                    {actionsUnread > 99 ? '99+' : actionsUnread}
                  </span>
                )}
              </NavLink>
            );
          })}
        </div>
      ))}
    </aside>
  );
}

const SIDEBAR_KEY = 'aiforge.sidebar.collapsed';

function Shell() {
  // Icons-only by DEFAULT (a wide 26" screen otherwise wastes a big gap between
  // the labelled panel and the content). Persisted; expand via the toolbar
  // "Show sidebar" toggle.
  const [collapsed, setCollapsed] = useState(() => {
    try { const v = localStorage.getItem(SIDEBAR_KEY); if (v !== null) return v === '1'; } catch { /* storage off */ }
    return true;
  });
  const location = useLocation();
  const toggle = () => setCollapsed(c => {
    const n = !c;
    try { localStorage.setItem(SIDEBAR_KEY, n ? '1' : '0'); } catch { /* storage off */ }
    return n;
  });
  return (
    <div className={`shell${collapsed ? ' collapsed' : ''}`}>
      <Sidebar />
      <TopBar onToggleSidebar={toggle} collapsed={collapsed} />
      <main className={`page${location.pathname.startsWith('/chat') || location.pathname.startsWith('/projects') ? ' page-wide' : ''}`}>
        {/* key on the first path SEGMENT so switching views resets the boundary,
            but a param change within a view (/tickets/1→/tickets/2) doesn't
            needlessly remount the view and drop its transient state. */}
        <ErrorBoundary key={location.pathname.split('/').slice(0, 2).join('/')}>
        <Suspense fallback={<RouteFallback />}>
          <Routes>
            <Route path="/" element={<Home />} />
            {/* Dashboard and Board were removed; old bookmarks land on Tickets. */}
            <Route path="/dashboard" element={<Navigate to="/tickets" replace />} />
            <Route path="/board" element={<Navigate to="/tickets" replace />} />
            <Route path="/actions" element={<Actions />} />
            <Route path="/tickets" element={<Tickets />} />
            <Route path="/tickets/:id" element={<TicketDetail />} />
            <Route path="/jobs" element={<Jobs />} />
            <Route path="/projects" element={<Projects />} />
            <Route path="/projects/:name" element={<ProjectChat />} />
            <Route path="/chat" element={<Chat />} />
            <Route path="/skills" element={<Library kind="skills" />} />
            <Route path="/workflows" element={<Library kind="workflows" />} />
            <Route path="/rules" element={<Library kind="rules" />} />
            <Route path="/tools" element={<Tools />} />
            <Route path="/agents" element={<Agents />} />
            <Route path="/logs" element={<Logs />} />
            <Route path="/logs/:role" element={<Logs />} />
            <Route path="/memory" element={<Memory />} />
            {/* Legacy Settings merged into Home/Setup; redirect old links. */}
            <Route path="/settings" element={<Navigate to="/" replace />} />
            <Route path="/trace/:id" element={<Trace />} />
            <Route path="/llm-trace/:id" element={<LlmTrace />} />
            <Route path="/workflow" element={<WorkflowGraph />} />
            <Route path="/perf"     element={<Perf />} />
          </Routes>
        </Suspense>
        </ErrorBoundary>
      </main>
    </div>
  );
}

const root = document.getElementById('root');
if (root) {
  createRoot(root).render(
    <React.StrictMode>
      <QueryClientProvider client={qc}>
        <BrowserRouter basename="/ui">
          <Shell />
        </BrowserRouter>
        <Toaster
          theme="dark"
          position="bottom-right"
          richColors
          closeButton
          toastOptions={{
            style: {
              background: 'var(--bg-3)',
              border: '1px solid var(--border-1)',
              color: 'var(--fg-0)',
            },
          }}
        />
      </QueryClientProvider>
    </React.StrictMode>,
  );
}
