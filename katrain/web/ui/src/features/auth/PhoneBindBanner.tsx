import { useEffect, useRef, useState } from 'react';
import { Box, Button, Typography } from '@mui/material';
import { API, type PhoneBindingStatus } from '../../api';
import { useAuth } from '../../context/AuthContext';
import { useTranslation } from '../../hooks/useTranslation';
import PhoneBindDialog, { canBindPhone } from './PhoneBindDialog';

const DAY_MS = 24 * 60 * 60 * 1000;
const BANNER_KEY_PREFIX = 'smartbox_bind_banner_v1:u:';

interface DismissState {
  count: number;
  until: number;
}

const getDismissKey = (user: { uuid?: string; username: string }) =>
  `${BANNER_KEY_PREFIX}${(user.uuid || user.username).trim()}`;

const readDismissState = (key: string): DismissState => {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return { count: 0, until: 0 };
    const parsed = JSON.parse(raw) as Partial<DismissState>;
    const count = typeof parsed.count === 'number' && Number.isFinite(parsed.count) && parsed.count >= 0 ? Math.floor(parsed.count) : 0;
    const until = typeof parsed.until === 'number' && Number.isFinite(parsed.until) ? parsed.until : 0;
    return { count, until };
  } catch {
    return { count: 0, until: 0 };
  }
};

const isDismissedNow = (key: string): boolean => {
  const { until } = readDismissState(key);
  return until > Date.now();
};

const writeDismiss = (key: string): void => {
  try {
    const prev = readDismissState(key);
    const nextCount = prev.count + 1;
    const days = nextCount <= 2 ? 7 : 30;
    localStorage.setItem(key, JSON.stringify({ count: nextCount, until: Date.now() + days * DAY_MS }));
  } catch {
    // Storage unavailable (private mode / quota); keep dismissed for this mount only.
  }
};

export default function PhoneBindBanner() {
  const { user, isGuest, isStrictBoxKiosk, identityKey, token } = useAuth();
  const { t } = useTranslation();
  const eligible = canBindPhone(user, isGuest) && !isStrictBoxKiosk;
  const dismissKey = eligible && user ? getDismissKey(user) : '';
  const currentIdentity = useRef({ identityKey, token });
  currentIdentity.current = { identityKey, token };
  const [snapshot, setSnapshot] = useState<{ identityKey: string | null; token: string | null; status: PhoneBindingStatus | null } | null>(null);
  const [dismissed, setDismissed] = useState<boolean>(() => (dismissKey ? isDismissedNow(dismissKey) : false));
  const [open, setOpen] = useState(false);

  useEffect(() => {
    setOpen(false);
    setSnapshot(null);
    const initiallyDismissed = dismissKey ? isDismissedNow(dismissKey) : false;
    setDismissed(initiallyDismissed);
    if (!eligible || initiallyDismissed) return;
    const request = new AbortController();
    const captured = { identityKey, token };
    const current = () =>
      !request.signal.aborted
      && currentIdentity.current.identityKey === captured.identityKey
      && currentIdentity.current.token === captured.token;
    void API.phoneStatus(token, request.signal)
      .then(status => { if (current()) setSnapshot({ ...captured, status }); })
      .catch(() => { if (current()) setSnapshot(null); });
    return () => request.abort();
  }, [eligible, identityKey, token, dismissKey]);

  useEffect(() => {
    if (!eligible) return;
    const handleBound = (event: Event) => {
      const detail = (event as CustomEvent<{ identityKey?: string | null; masked_phone?: string }>).detail;
      if (!detail || detail.identityKey !== currentIdentity.current.identityKey || !detail.masked_phone) return;
      if (currentIdentity.current.identityKey === identityKey && currentIdentity.current.token === token) {
        setSnapshot({ identityKey, token, status: { bound: true, masked_phone: detail.masked_phone } });
      }
    };
    window.addEventListener('smartbox:phone-bound', handleBound);
    return () => window.removeEventListener('smartbox:phone-bound', handleBound);
  }, [eligible, identityKey, token]);

  if (!eligible) return null;
  const owned = snapshot?.identityKey === identityKey && snapshot?.token === token ? snapshot : null;
  const showBanner = Boolean(owned?.status && owned.status.bound === false && !dismissed);
  if (!showBanner && !open) return null;

  const dismiss = () => {
    if (dismissKey) writeDismiss(dismissKey);
    setDismissed(true);
  };

  return <>
    {showBanner && (
      <Box
        role="region"
        aria-label={t('auth:bind_banner_label', '手机号绑定提示')}
        data-testid="phone-bind-banner"
        sx={{
          flex: 'none',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: 1,
          px: 2,
          py: 0.75,
          minHeight: 40,
          bgcolor: 'background.paper',
          borderBottom: '1px solid',
          borderColor: 'divider',
        }}
      >
        <Typography variant="body2" color="text.secondary">
          {t('auth:bind_banner_text', '绑定手机号，支持短信登录与找回密码，首次验证送20积分')}
        </Typography>
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexShrink: 0 }}>
          <Button size="small" variant="contained" onClick={() => setOpen(true)} sx={{ minHeight: 32 }}>
            {t('auth:bind_banner_cta', '立即绑定')}
          </Button>
          <Button size="small" variant="text" onClick={dismiss} sx={{ minHeight: 32, color: 'text.secondary' }}>
            {t('auth:bind_banner_dismiss', '暂不')}
          </Button>
        </Box>
      </Box>
    )}
    <PhoneBindDialog
      open={open}
      onClose={() => setOpen(false)}
      onBound={status => {
        if (currentIdentity.current.identityKey === identityKey && currentIdentity.current.token === token) {
          setSnapshot({ identityKey, token, status });
        }
      }}
    />
  </>;
}
