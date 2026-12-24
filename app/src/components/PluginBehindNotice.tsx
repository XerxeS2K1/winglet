import Constants from 'expo-constants';
import { router } from 'expo-router';
import { Text, View } from 'react-native';
import { pluginBehind } from '../lib/pluginPair';
import { isOwner, useServerState } from '../lib/store';
import { makeStyles, useTheme } from '../lib/themeContext';
import type { Server } from '../lib/types';
import { CircleArrowUp } from './icons';
import { Button, Card } from './ui';

/** The app is newer than the server plugin it talks to: say so, and take the owner to the one-tap update. */
export function PluginBehindNotice({ server, onServerScreen = false }: { server: Server; onServerScreen?: boolean }) {
  const t = useTheme();
  const s = useStyles();
  const rt = useServerState(server.id);
  const app = Constants.expoConfig?.version;
  const plugin = rt?.info?.version;
  if (!isOwner(rt) || !pluginBehind(app, plugin)) return null;
  return (
    <Card style={{ gap: 10, marginTop: 14 }}>
      <View style={s.row}>
        <CircleArrowUp size={18} color={t.colors.warning} />
        <Text style={s.lead}>The server plugin ({plugin}) is behind this app ({app}). New features need both.</Text>
      </View>
      {onServerScreen ? null : <Button size="sm" variant="tonal" title="Update the plugin" onPress={() => router.push('/server')} />}
    </Card>
  );
}

const useStyles = makeStyles((t) => ({
  row: { flexDirection: 'row', gap: 10, alignItems: 'center' },
  lead: { ...t.type.bodyStrong, color: t.colors.text, flex: 1 },
}));
