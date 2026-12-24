import { router, useFocusEffect } from 'expo-router';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Text, View } from 'react-native';
import Animated, { FadeIn } from 'react-native-reanimated';
import { JobSheet } from '../components/JobSheet';
import { ReachingIt } from '../components/ReachingIt';
import { ServerAutoUpdateCard } from '../components/ServerAutoUpdate';
import {
  Check, CircleAlert, CircleArrowUp, CirclePause, CircleHelp, RefreshCw, RotateCw, ScrollText, ShieldCheck,
} from '../components/icons';
import { Screen } from '../components/Screen';
import { withSelectedServer } from '../components/ServerScreen';
import { Sheet } from '../components/Sheet';
import { Button, Card, ListGroup, ListRow, SectionHeader, Skeleton, Toggle } from '../components/ui';
import { PluginBehindNotice } from '../components/PluginBehindNotice';
import { VerifyNotice } from '../components/VerifyPhone';
import { agoText } from '../lib/agent';
import { api, ApiError, signedApi } from '../lib/api';
import { bytes, duration, idempotencyKey } from '../lib/control';
import { haptic } from '../lib/haptics';
import { spring, useReducedMotion } from '../lib/motion';
import { isOwner, useApp, useServerState } from '../lib/store';
import { checkServerUpdates } from '../lib/serverUpdates';
import { makeStyles, useTheme } from '../lib/themeContext';
import type { Job, PauseState, SystemInfo, UpdatesInfo } from '../lib/types';

type Confirm = 'restart' | 'hermes' | 'winglet';
const serverScope = (server: { id: string; url: string; deviceId: string }) => `${server.id}:${server.url}:${server.deviceId}`;
const JOB_LABEL: Record<Job['kind'], string> = {
  restart: 'Restart', hermes_update: 'Hermes update', winglet_update: 'Winglet update',
  skill_install: 'Skill install', skill_uninstall: 'Skill removal', mcp_install: 'MCP server install',
  pet_install: 'Pet install',
};

/**
 * The machine your agent runs on, all in one place: how it's doing, the controls that keep it running, how phones reach
 * it, and the people who can. Every phone can open it; the owner-only parts (health, controls, Hermes updates, logs) show
 * only to an owner of the main bot, as the separate screens they came from did.
 */
export default withSelectedServer(ServerScreen);

function ServerScreen() {
  const t = useTheme();
  const s = useStyles();
  const reduced = useReducedMotion();
  const server = useApp((st) => st.servers.find((x) => x.id === st.selection.serverId) ?? st.servers[0]);
  const rt = useServerState(server?.id);
  const servers = useApp((st) => st.servers);
  // A child bot shares its parent's machine: the address and tunnel are the parent's, and it never had the owner controls.
  const child = !!server?.parent;
  const reach = (child ? servers.find((x) => x.id === server?.parent) : undefined) ?? server;
  const canControl = !!rt?.info?.features?.control && isOwner(rt) && !child;
  const scope = server ? serverScope(server) : '';
  const currentScope = useRef(scope); currentScope.current = scope;
  const [infoSnapshot, setInfo] = useState<{ scope: string; value: SystemInfo } | null>(null);
  const [updateSnapshot, setUpdates] = useState<{ scope: string; value: UpdatesInfo } | null>(null);
  const info = infoSnapshot?.scope === scope ? infoSnapshot.value : null;
  const updates = updateSnapshot?.scope === scope ? updateSnapshot.value : null;
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState('');
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [pausing, setPausing] = useState(false);
  const active = useRef(true);
  const focused = useRef(true);
  const focusGeneration = useRef(0);
  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);

  // The poll below must not restart on every store write: keep the latest server object in a ref and key `load` on the
  // scope (id, address, device) instead, so only a different server or address restarts it.
  const latestServer = useRef(server); latestServer.current = server;
  const load = useCallback(() => {
    const server = latestServer.current;
    if (!server) return;
    const requestedScope = serverScope(server);
    api<SystemInfo>(server, '/api/system').then((d) => {
      if (active.current && currentScope.current === requestedScope) { setInfo({ scope: requestedScope, value: d }); setError(''); }
    }).catch((e) => { if (active.current && currentScope.current === requestedScope) setError((e as Error).message); });
  }, [scope]);
  const check = useCallback((force = false) => {
    if (!server) return;
    setChecking(true);
    const requestedScope = serverScope(server);
    checkServerUpdates(server, force).then((value) => {
      if (active.current && currentScope.current === requestedScope) setUpdates({ scope: requestedScope, value });
    }).catch(() => undefined).finally(() => { if (active.current && currentScope.current === requestedScope) setChecking(false); });
  }, [server]);

  // Health is live: refresh while the screen is open, and again when the server comes back.
  useFocusEffect(useCallback(() => {
    focused.current = true;
    load();
    const id = setInterval(load, 15000);
    return () => { focused.current = false; focusGeneration.current++; clearInterval(id); };
  }, [load]));
  useEffect(() => { if (canControl) check(); }, [check, canControl]);
  const online = rt?.status === 'online';
  const wasOnline = useRef(online);
  useEffect(() => { if (online && !wasOnline.current) load(); wasOnline.current = online; }, [online, load]);

  if (!server) return null;
  const paused: PauseState = rt?.paused !== undefined ? rt.paused : info?.paused ?? null;

  const setPaused = async (on: boolean) => {
    setPausing(true);
    try {
      const r = await signedApi<{ paused: PauseState }>(server, 'POST', '/api/system/pause', { paused: on });
      useApp.setState((st) => ({ runtime: { ...st.runtime, [server.id]: { ...st.runtime[server.id], paused: r.paused } } }));
      haptic.success();
    } catch (e) {
      haptic.error();
      useApp.getState().toast({ serverId: server.id, title: on ? "Couldn't pause" : "Couldn't resume", body: (e as Error).message });
    } finally {
      setPausing(false);
    }
  };

  const start = async (what: Confirm) => {
    setConfirm(null);
    const path = what === 'restart' ? '/api/system/restart' : '/api/system/update';
    // The phone names the version it was shown; the server accepts it only if it is still the newest release.
    const version = what === 'winglet' ? updates?.winglet.latest_release?.version : undefined;
    const body = { ...(what === 'restart' ? {} : { target: what }), ...(version ? { version } : {}), idempotency_key: idempotencyKey() };
    const send = () => signedApi<{ job: Job }>(server, 'POST', path, body);
    try {
      // The same key on a retry returns the job the first try started, so a dropped reply is safe.
      const r = await send().catch((e) => (e instanceof ApiError && e.status === 0 ? send() : Promise.reject(e)));
      setJob(r.job);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.data?.job) { setJob(e.data.job as Job); return; }
      haptic.error();
      useApp.getState().toast({ serverId: server.id, title: "Couldn't start", body: (e as Error).message });
    }
  };

  const host = info?.host;
  return (
    <Screen title="Server">
      {canControl && error && !info ? <Text style={s.error}>{error}</Text> : null}
      <VerifyNotice server={server} />
      <PluginBehindNotice server={server} onServerScreen />
      {canControl ? <StatusCard info={info} paused={paused} online={online} /> : null}

      {canControl ? <SectionHeader title="Health" /> : null}
      {!canControl ? null : !host ? <Skeleton height={150} radius={t.radius.lg} /> : (
        <Animated.View entering={reduced ? undefined : FadeIn.duration(180)} style={{ gap: t.space.md }}>
          {host.cpu_percent !== undefined || host.memory || host.disk ? (
            <View style={s.meters}>
              {host.cpu_percent !== undefined ? <Meter label="Processor" percent={host.cpu_percent}
                detail={host.cpu_count ? `${host.cpu_count} cores` : ''} /> : null}
              {host.memory ? <Meter label="Memory" percent={host.memory.percent} detail={`${bytes(host.memory.used)} / ${bytes(host.memory.total)}`} /> : null}
              {host.disk ? <Meter label="Disk" percent={host.disk.percent} detail={`${bytes(host.disk.used)} / ${bytes(host.disk.total)}`} /> : null}
            </View>
          ) : null}
          {(!host.memory && host.load_avg) || host.system || host.arch || host.uptime_seconds ? (
            <ListGroup>
              {!host.memory && host.load_avg ? <ListRow title="Load" value={host.load_avg.map((n) => n.toFixed(2)).join(' / ')} /> : null}
              {host.system ? <ListRow title="System" value={host.system} /> : null}
              {host.arch ? <ListRow title="Architecture" value={host.arch} /> : null}
              {host.uptime_seconds ? <ListRow title="Machine uptime" value={duration(host.uptime_seconds)} /> : null}
            </ListGroup>
          ) : null}
        </Animated.View>
      )}

      {canControl ? <SectionHeader title="Controls" /> : null}
      {canControl ? <ListGroup>
        {info?.can_pause !== false ? (
          <ListRow icon={<CirclePause size={18} color={paused ? t.colors.warning : t.colors.textSecondary} />}
            iconColor={paused ? t.colors.warning : undefined} title="Pause new work"
            subtitle="New work waits; running tasks finish."
            right={<Toggle label="Pause new work" value={!!paused} onValueChange={(on) => !pausing && setPaused(on)} />} />
        ) : null}
        <ListRow icon={<RotateCw size={18} color={t.colors.textSecondary} />} title="Restart"
          onPress={() => setConfirm('restart')} />
      </ListGroup> : null}

      {reach ? <ReachingIt server={reach} showVersions={!canControl} /> : null}

      <SectionHeader title="Updates" right={canControl ? (
        <Button size="sm" variant="ghost" title={checking ? 'Checking…' : 'Check now'} disabled={checking}
          icon={<RefreshCw size={14} color={t.colors.textSecondary} />} onPress={() => check(true)} />
      ) : undefined} />
      <ListGroup>
        {canControl ? <UpdateRow name="Hermes" version={info?.hermes_version || updates?.hermes.current_version} {...hermesUpdate(updates)}
          onUpdate={() => setConfirm('hermes')} /> : null}
        {canControl && wingletReady(updates) ? (
          <UpdateRow name="Winglet plugin" version={info?.version || updates?.winglet.current || undefined}
            status={`${updates?.winglet.latest_release?.version} is ready. It installs when the bot is idle, then restarts.`}
            available onUpdate={() => setConfirm('winglet')} />
        ) : (
          <ListRow icon={<CircleArrowUp size={18} color={t.colors.textSecondary} />} title="Winglet plugin"
            value={info?.updatedAt ? `Updated ${whenText(info.updatedAt)}` : info ? 'Update time unavailable' : undefined} />
        )}
      </ListGroup>
      {isOwner(rt) ? <ServerAutoUpdateCard /> : null}

      {!child && rt?.info?.features?.roles ? (
        <>
          <SectionHeader title="Devices" />
          <ListGroup>
            <ListRow icon={<ShieldCheck size={18} color={t.colors.textSecondary} />} title="Devices"
              value={rt.me ? rt.me.role === 'owner' ? 'Owner' : 'Member' : undefined} onPress={() => router.push('/devices')} />
          </ListGroup>
        </>
      ) : null}

      {canControl ? <><SectionHeader title="Tools" />
      <ListGroup>
        <ListRow icon={<ScrollText size={18} color={t.colors.textSecondary} />} title="Logs"
          onPress={() => router.push('/logs')} />
        <ListRow icon={<ShieldCheck size={18} color={t.colors.textSecondary} />} title="Activity"
          onPress={() => router.push('/activity')} />
      </ListGroup></> : null}

      {canControl && info?.jobs.length ? (
        <>
          <SectionHeader title="Recent" />
          <ListGroup>
            {info.jobs.map((j) => (
              <ListRow key={j.id} title={JOB_LABEL[j.kind]} subtitle={j.detail.message} value={agoText(j.created_at)}
                icon={j.state === 'succeeded' ? <Check size={18} color={t.colors.success} />
                  : j.state === 'failed' ? <CircleAlert size={18} color={t.colors.danger} />
                  : j.state === 'running' ? <RotateCw size={18} color={t.colors.textSecondary} /> : <CircleHelp size={18} color={t.colors.warning} />}
                iconColor={j.state === 'succeeded' ? t.colors.success : j.state === 'failed' ? t.colors.danger : undefined}
                onPress={() => setJob(j)} />
            ))}
          </ListGroup>
        </>
      ) : null}

      <ConfirmSheet what={confirm} bot={server.bot.title} onCancel={() => setConfirm(null)} onConfirm={start} />
      <JobSheet key={serverScope(server)} server={server} job={job} onClose={() => setJob(null)} onDone={() => { load(); check(); }} />
    </Screen>
  );
}

/** "09:41" for today, or a short date for an older update. */
function whenText(value: number | string): string {
  const date = typeof value === 'number' ? new Date(value > 1e12 ? value : value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return 'unknown';
  const sameDay = date.toDateString() === new Date().toDateString();
  return sameDay ? date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
    : date.toLocaleDateString([], { day: 'numeric', month: 'short' });
}

function wingletReady(u: UpdatesInfo | null): boolean {
  const w = u?.winglet;
  return !!w?.update_available && !!w.latest_release?.version && w.requires_hermes_ok !== false;
}

function hermesUpdate(u: UpdatesInfo | null): { status: string; available: boolean } {
  const h = u?.hermes;
  if (!h) return { status: 'Checking…', available: false };
  if (h.error) return { status: h.error, available: false };
  if (h.update_available) {
    const what = h.behind && h.behind > 0 ? `${h.behind} new change${h.behind === 1 ? '' : 's'}` : 'An update is ready';
    return h.can_apply ? { status: what, available: true }
      : { status: `${what}. Update with \`${h.update_command || 'hermes update'}\` on the server.`, available: false };
  }
  return { status: h.message || 'Up to date', available: false };
}

/** How the server is doing, at a glance: its state, big, then the versions and phones as small figures. */
function StatusCard({ info, paused, online }: { info: SystemInfo | null; paused: PauseState; online: boolean }) {
  const t = useTheme();
  const s = useStyles();
  const reduced = useReducedMotion();
  const tone = !online ? t.colors.textTertiary : paused ? t.colors.warning : t.colors.success;
  const toneSoft = !online ? t.colors.surface : paused ? t.colors.warningSoft : t.colors.successSoft;
  const label = !online ? 'Offline' : paused ? 'Paused' : 'Running';
  if (!info) return <Skeleton height={168} radius={t.radius.lg} style={{ marginTop: t.space.xl }} />;
  const why = paused ? `${paused.reason || 'New work is on hold.'}${paused.engaged_at ? ` Since ${new Date(paused.engaged_at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}` : ''}` : '';
  return (
    <Animated.View entering={reduced ? undefined : FadeIn.duration(180)}>
      <SectionHeader title="Status" />
      <Card style={s.status}>
        <View style={s.statusHead} accessible accessibilityLabel={`${label}, up ${duration(info.uptime_seconds)}${why ? `. ${why}` : ''}`}>
          <View style={[s.statusRing, { backgroundColor: toneSoft }]}><View style={[s.statusDot, { backgroundColor: tone }]} /></View>
          <View style={{ flex: 1, minWidth: 0 }}>
            <Text style={s.statusLabel}>{label}</Text>
            <Text style={s.statusUp}>Up {duration(info.uptime_seconds)}</Text>
          </View>
        </View>
        {why ? <Text style={s.statusWhy}>{why}</Text> : null}
        <View style={s.figures}>
          <Figure label="Hermes" value={info.hermes_version || '—'} />
          <Figure label="Winglet" value={info.version} />
          <Figure label="Phones" value={String(info.devices)} />
        </View>
      </Card>
    </Animated.View>
  );
}

function Figure({ label, value }: { label: string; value: string }) {
  const s = useStyles();
  return (
    <View style={s.figure} accessible accessibilityLabel={`${label}: ${value}`}>
      <Text style={s.figureValue} numberOfLines={1}>{value}</Text>
      <Text style={s.figureLabel} numberOfLines={1}>{label}</Text>
    </View>
  );
}

/** A frosted tile: the percentage big, a bar that fills, and what it's out of. */
function Meter({ label, percent, detail }: { label: string; percent: number; detail: string }) {
  const t = useTheme();
  const s = useStyles();
  const full = percent >= 90;
  const sub = [detail, full ? 'Nearly full' : ''].filter(Boolean).join(' — ');
  return (
    <View style={s.meter} accessible accessibilityLabel={`${label}: ${Math.round(percent)}%${sub ? `, ${sub}` : ''}`}>
      <Text style={s.figureLabel} numberOfLines={1}>{label}</Text>
      <Text style={s.meterValue}>{Math.round(percent)}%</Text>
      <View style={s.track}>
        <View style={[s.fill, { width: `${Math.max(2, Math.min(100, percent))}%`, backgroundColor: full ? t.colors.warning : t.colors.accent }]} />
      </View>
      {sub ? <Text style={[s.meterDetail, full && { color: t.colors.warning }]} numberOfLines={2}>{sub}</Text> : null}
    </View>
  );
}

function UpdateRow({ name, version, status, available, onUpdate }: {
  name: string; version?: string; status: string; available: boolean; onUpdate: () => void;
}) {
  const t = useTheme();
  return (
    <ListRow icon={<CircleArrowUp size={18} color={available ? t.colors.success : t.colors.textSecondary} />}
      iconColor={available ? t.colors.success : undefined} title={name} value={version} subtitle={status}
      right={available ? <Button size="sm" title="Update" onPress={onUpdate} /> : undefined} />
  );
}

function ConfirmSheet({ what, bot, onCancel, onConfirm }: { what: Confirm | null; bot: string; onCancel: () => void; onConfirm: (w: Confirm) => void }) {
  const s = useStyles();
  const [last, setLast] = useState<Confirm | null>(what);
  if (what && what !== last) setLast(what);
  const w = what ?? last;
  if (!w) return null;
  const copy = {
    restart: { title: 'Restart now?', body: `${bot} stops and starts again. Every platform reconnects within a few seconds, and a reply that's being written is cut off.`, action: 'Restart' },
    winglet: { title: 'Update the Winglet plugin?', body: 'The server plugin downloads the matching release, backs itself up, installs it and restarts. Chats pause for a minute. If something goes wrong it puts the old version back.', action: 'Update plugin' },
    hermes: { title: 'Update Hermes?', body: 'Hermes downloads the update, installs it and restarts. Chats pause for a minute or two. If something goes wrong, the log shows why.', action: 'Update and restart' },
  }[w];
  return (
    <Sheet visible={!!what} onClose={onCancel} title={copy.title}>
      <View style={{ gap: 14, paddingHorizontal: 4 }}>
        <Text style={s.confirmBody}>{copy.body}</Text>
        <Button title={copy.action} onPress={() => onConfirm(w)} />
        <Button title="Cancel" variant="ghost" onPress={onCancel} />
      </View>
    </Sheet>
  );
}

const useStyles = makeStyles((t) => ({
  error: { ...t.type.callout, color: t.colors.danger, marginTop: 10 },
  note: { ...t.type.caption, color: t.colors.textSecondary },
  status: { gap: t.space.lg, padding: t.space.xl },
  statusHead: { flexDirection: 'row', alignItems: 'center', gap: t.space.lg },
  statusRing: { width: 48, height: 48, borderRadius: t.radius.pill, alignItems: 'center', justifyContent: 'center' },
  statusDot: { width: 14, height: 14, borderRadius: t.radius.pill },
  statusLabel: { ...t.type.display, color: t.colors.text },
  statusUp: { ...t.type.callout, color: t.colors.textSecondary },
  statusWhy: { ...t.type.callout, color: t.colors.textSecondary },
  figures: { flexDirection: 'row', gap: t.space.sm, borderTopWidth: 1, borderTopColor: t.colors.border, paddingTop: t.space.lg },
  figure: { flex: 1, minWidth: 0, gap: 2 },
  figureValue: { ...t.type.heading, color: t.colors.text },
  figureLabel: { ...t.type.caption, color: t.colors.textSecondary },
  meters: { flexDirection: 'row', flexWrap: 'wrap', gap: t.space.md },
  meter: {
    flexGrow: 1, flexBasis: 140, minWidth: 0, gap: t.space.xs, padding: t.space.lg, borderRadius: t.radius.lg,
    backgroundColor: t.colors.surface, borderWidth: 1, borderColor: t.colors.border,
  },
  meterValue: { ...t.type.display, color: t.colors.text },
  track: { height: 6, borderRadius: t.radius.pill, backgroundColor: t.colors.border, overflow: 'hidden', marginTop: t.space.xs },
  fill: { height: 6, borderRadius: t.radius.pill },
  meterDetail: { ...t.type.caption, color: t.colors.textTertiary, marginTop: t.space.xs },
  confirmBody: { ...t.type.body, color: t.colors.textSecondary },
}));
