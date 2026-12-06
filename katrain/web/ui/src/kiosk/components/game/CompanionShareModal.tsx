import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
} from '@mui/material';
import { useLocation } from 'react-router-dom';
import QRCode from 'qrcode';
import { useCompanion } from '../../../companion/CompanionContext';
import { apiFetch } from '../../../utils/apiBase';

interface DemoApStatus {
  active?: boolean;
  ssid?: string | null;
  ip?: string | null;
  busy?: boolean;
  error?: string | null;
}

interface CompanionQrResponse {
  pair_code?: string;
  pair_url?: string;
  qr_svg?: string;
  expires_in?: number;
  device_id?: string | null;
  cloud_online?: boolean;
  bind_code?: string | null;
  bind_url?: string | null;
  bind_qr_svg?: string | null;
  bind_expires_in?: number;
  demo_ap?: DemoApStatus;
}

export function CompanionShareModal({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const { pathname } = useLocation();
  const { updateSurface } = useCompanion();
  const syncedOpenRef = useRef(false);
  const [tab, setTab] = useState<'wechat' | 'lan'>('lan');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [qrData, setQrData] = useState<CompanionQrResponse | null>(null);
  const [lanQrImageUrl, setLanQrImageUrl] = useState<string | null>(null);
  const [bindQrImageUrl, setBindQrImageUrl] = useState<string | null>(null);
  const [apBusy, setApBusy] = useState(false);

  const loadQr = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await apiFetch('/api/companion/qr', { cache: 'no-store' });
      if (!response.ok) {
        if (response.status === 409) {
          throw new Error('请先在智星盒登录或进入对局后再共享大屏');
        }
        throw new Error(`无法生成配对二维码 (${response.status})`);
      }
      const data = (await response.json()) as CompanionQrResponse;
      setQrData(data);
      const hasWechat = Boolean(data.cloud_online && (data.bind_qr_svg || data.bind_url));
      setTab(hasWechat ? 'wechat' : 'lan');

      if (data.bind_qr_svg && data.bind_qr_svg.trim().startsWith('<svg')) {
        setBindQrImageUrl(`data:image/svg+xml;charset=utf-8,${encodeURIComponent(data.bind_qr_svg)}`);
      } else if (data.bind_url) {
        try {
          const svg = await QRCode.toString(data.bind_url, {
            type: 'svg',
            width: 192,
            margin: 1,
            color: { dark: '#0f172a', light: '#ffffff' },
          });
          setBindQrImageUrl(`data:image/svg+xml;utf8,${encodeURIComponent(svg)}`);
        } catch {
          setBindQrImageUrl(null);
        }
      } else {
        setBindQrImageUrl(null);
      }

      if (data.qr_svg && data.qr_svg.trim().startsWith('<svg')) {
        setLanQrImageUrl(`data:image/svg+xml;charset=utf-8,${encodeURIComponent(data.qr_svg)}`);
      } else if (data.pair_url) {
        try {
          const svg = await QRCode.toString(data.pair_url, {
            type: 'svg',
            width: 192,
            margin: 1,
            color: { dark: '#0f172a', light: '#ffffff' },
          });
          setLanQrImageUrl(`data:image/svg+xml;utf8,${encodeURIComponent(svg)}`);
        } catch {
          setLanQrImageUrl(null);
        }
      } else {
        setLanQrImageUrl(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法连接大屏伴侣网关');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) {
      void loadQr();
      if (!syncedOpenRef.current && pathname.startsWith('/kiosk/play/')) {
        syncedOpenRef.current = true;
        const m = /\/game\/([^/]+)|\/room\/([^/]+)/.exec(pathname);
        void updateSurface({
          mode: 'go',
          route: pathname,
          session_id: m ? (m[1] || m[2] || null) : null,
          intent: 'sync_focus',
        });
      }
    } else {
      syncedOpenRef.current = false;
    }
  }, [open, loadQr, pathname, updateSurface]);

  const toggleDemoAp = async (enable: boolean) => {
    setApBusy(true);
    setError(null);
    try {
      const response = await apiFetch(enable ? '/api/companion/demo-ap/start' : '/api/companion/demo-ap/stop', {
        method: 'POST',
      });
      if (!response.ok) {
        const body = await response.json().catch(() => ({})) as { detail?: string; error?: string };
        throw new Error(body.detail || body.error || `操作失败 (${response.status})`);
      }
      await loadQr();
    } catch (err) {
      setError(err instanceof Error ? err.message : '热点切换失败');
    } finally {
      setApBusy(false);
    }
  };

  const apActive = Boolean(qrData?.demo_ap?.active);
  const isWechat = tab === 'wechat';
  const activeImageUrl = isWechat ? bindQrImageUrl : lanQrImageUrl;

  return (
    <Dialog open={open} onClose={onClose} maxWidth="md" fullWidth data-testid="companion-share-modal">
      <DialogTitle sx={{ pb: 1 }}>大屏观看 · 手机 / 平板 / 电脑同步</DialogTitle>
      <DialogContent sx={{ pt: 1, pb: 1.5 }}>
        <Box sx={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 1, mb: 2 }}>
          <Button
            variant={isWechat ? 'contained' : 'outlined'}
            role="tab"
            aria-selected={isWechat}
            onClick={() => setTab('wechat')}
          >
            微信小程序绑定（推荐）
          </Button>
          <Button
            variant={!isWechat ? 'contained' : 'outlined'}
            role="tab"
            aria-selected={!isWechat}
            onClick={() => setTab('lan')}
          >
            局域网直连 / 演示热点
          </Button>
        </Box>
        {loading && (
          <Box sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
            <CircularProgress size={36} />
          </Box>
        )}
        {error && <Alert severity="warning" sx={{ width: '100%', mb: 1.5 }}>{error}</Alert>}
        {qrData && !loading && (
          <Box
            sx={{
              display: 'grid',
              gridTemplateColumns: { xs: '1fr', sm: 'auto 1fr' },
              gap: 2.5,
              alignItems: 'center',
            }}
          >
            {activeImageUrl && (
              <Box sx={{ p: 1.25, bgcolor: '#ffffff', borderRadius: 2, justifySelf: 'center' }}>
                <img src={activeImageUrl} alt="大屏伴侣配对二维码" width={188} height={188} style={{ display: 'block' }} />
              </Box>
            )}
            {isWechat ? (
              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1, minWidth: 0 }}>
                <Typography variant="body1" sx={{ fontWeight: 600 }}>
                  微信「扫一扫」即可绑定智星盒并在大屏同步围棋与全部棋类
                </Typography>
                {qrData.bind_url ? (
                  <Typography variant="body2" color="text.secondary" sx={{ wordBreak: 'break-all' }}>
                    {qrData.bind_url}
                  </Typography>
                ) : (
                  <Typography variant="body2" color="warning.main">
                    云中继暂未在线或设备未激活，请检查 Wi-Fi 或切换「局域网直连 / 演示热点」
                  </Typography>
                )}
                <Typography variant="body2" color="text.secondary">
                  一次性绑定码有效期 {Math.round((qrData.bind_expires_in ?? qrData.expires_in ?? 300) / 60)} 分钟
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  设备：{qrData.device_id || '未激活'} · {qrData.cloud_online ? '● 云中继在线' : '● 云中继离线'}
                </Typography>
              </Box>
            ) : (
              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1, minWidth: 0 }}>
                <Typography variant="body1" sx={{ fontWeight: 600 }}>
                  扫码即可在 iPad / 手机 / 电脑大屏同步下棋与看课
                </Typography>
                {qrData.pair_url && (
                  <Typography variant="body2" color="text.secondary" sx={{ wordBreak: 'break-all' }}>
                    {qrData.pair_url}
                  </Typography>
                )}
                {qrData.expires_in && (
                  <Typography variant="body2" color="text.secondary">
                    一次性配对码有效期 {Math.round(qrData.expires_in / 60)} 分钟
                  </Typography>
                )}
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap', pt: 0.5 }}>
                  <Typography variant="body2">
                    {apActive
                      ? `临时热点已开启：${qrData.demo_ap?.ssid ?? 'SmartBox-Demo'} (${qrData.demo_ap?.ip ?? '10.42.0.1'})`
                      : '无局域网时可开启智星盒临时热点直连'}
                  </Typography>
                  <Button
                    variant="outlined"
                    data-testid="companion-demo-ap-toggle"
                    disabled={apBusy}
                    onClick={() => { void toggleDemoAp(!apActive); }}
                  >
                    {apActive ? '关闭临时热点' : '开启临时热点'}
                  </Button>
                </Box>
              </Box>
            )}
          </Box>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2, pt: 1, gap: 1 }}>
        <Button onClick={() => { void loadQr(); }} disabled={loading || apBusy}>
          刷新二维码
        </Button>
        <Button variant="contained" onClick={onClose}>
          关闭
        </Button>
      </DialogActions>
    </Dialog>
  );
}

export default CompanionShareModal;
