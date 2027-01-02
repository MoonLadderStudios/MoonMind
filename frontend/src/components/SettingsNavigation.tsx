import { Archive, Bot, Moon, Rows3, Settings, ShieldCheck, Sparkles } from 'lucide-react';
import { Link, useLocation } from 'react-router-dom';
import {
  destinationForPath,
  visibleSettingsDestinations,
  type DashboardDestination,
  type DashboardIconKey,
  type DashboardUiInfo,
} from '../lib/dashboardRoutes';

const ICONS: Partial<Record<DashboardIconKey, typeof Settings>> = {
  archive: Archive,
  bot: Bot,
  manifest: Rows3,
  moon: Moon,
  settings: Settings,
  'shield-check': ShieldCheck,
  sparkles: Sparkles,
};

export function DestinationIcon({ destination }: { destination: DashboardDestination }) {
  const Icon = ICONS[destination.iconKey] ?? Settings;
  return <Icon size={16} className="route-nav-icon" aria-hidden="true" />;
}

export function SettingsGear({ uiInfo }: { uiInfo: DashboardUiInfo | null }) {
  const { pathname } = useLocation();
  const destinations = visibleSettingsDestinations(uiInfo);
  const active = destinationForPath(pathname);
  const inSettings = active ? active.navigationGroup !== 'primary' : pathname === '/settings';
  const target = destinations[0];
  if (!target) return null;
  return (
    <Link to={target.canonicalPath} className={`settings-gear${inSettings ? ' active' : ''}`} aria-current={inSettings ? 'location' : undefined}>
      <Settings size={16} className="route-nav-icon" aria-hidden="true" />
      Settings
    </Link>
  );
}

export function SettingsNavigation({ uiInfo, mobile = false, availabilityUnknown = false }: {
  uiInfo: DashboardUiInfo | null;
  mobile?: boolean;
  availabilityUnknown?: boolean;
}) {
  const { pathname } = useLocation();
  const activeKey = destinationForPath(pathname)?.key;
  const destinations = visibleSettingsDestinations(uiInfo);
  const advanced = destinations.filter(({ navigationGroup }) => navigationGroup === 'advanced');
  const renderLink = (destination: DashboardDestination) => (
    <Link key={destination.key} to={destination.canonicalPath} aria-current={activeKey === destination.key ? 'page' : undefined}>
      <DestinationIcon destination={destination} />
      {destination.label}
    </Link>
  );
  if (!destinations.length) return null;
  return (
    <nav className={`settings-navigation${mobile ? ' settings-navigation--mobile' : ' collection-sidebar settings-navigation--desktop'}`} aria-label="Settings navigation">
      <h2 className="settings-navigation-heading">Settings</h2>
      {availabilityUnknown && !uiInfo ? <p role="note">Couldn't check which pages are available, so some may not open.</p> : null}
      {destinations.filter(({ navigationGroup }) => navigationGroup === 'settings').map(renderLink)}
      {advanced.length ? <>
        <h3 className="settings-navigation-heading">Advanced</h3>
        {advanced.map(renderLink)}
      </> : null}
    </nav>
  );
}
