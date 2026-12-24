import { useEffect } from 'react';
import { useApp } from './store';

/**
 * Marks the chat as covered while `active`: a sheet, a full-screen photo or any other surface drawn over a chat that
 * stays focused. Nothing is marked read behind it (see `unread.ts`). The release runs when `active` turns false and when
 * the component unmounts, so an error or a navigation while it is open cannot leave the chat covered for good.
 * Every overlay that can appear over a chat calls this; `tests/unreadCover.test.ts` lists them.
 */
export function useCoversChat(active: boolean, reason = 'sheet'): void {
  useEffect(() => (active ? useApp.getState().cover(reason) : undefined), [active, reason]);
}
