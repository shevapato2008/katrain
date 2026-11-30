import { interpolate } from '../../utils/interpolate';
import { useTranslation } from '../../../hooks/useTranslation';
import { useState, useEffect, useRef } from 'react';
import { KIOSK_MONO } from '../../theme';
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Typography,
  Box,
} from '@mui/material';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface CaptureGuideProps {
  positions: Array<{ row: number; col: number; color: number }>; // color: 1=black, 2=white
  onDismiss?: () => void;
  onExit?: () => void;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const COL_LETTERS = 'ABCDEFGHJKLMNOPQRST'; // GTP skips 'I'

/** Convert (row, col) on a 19x19 board to GTP notation, e.g. "D4". */
function toGTP(row: number, col: number): string {
  const letter = COL_LETTERS[col] ?? '?';
  const number = 19 - row;
  return `${letter}${number}`;
}


// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

const SKIP_DELAY_MS = 30_000;

const CaptureGuide = ({ positions, onDismiss, onExit }: CaptureGuideProps) => {
  const { t } = useTranslation();
  const [showSkip, setShowSkip] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    timerRef.current = setTimeout(() => setShowSkip(true), SKIP_DELAY_MS);
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  if (positions.length === 0) return null;

  // Determine the dominant color for the summary label.
  const colorCounts = positions.reduce<Record<number, number>>((acc, p) => {
    acc[p.color] = (acc[p.color] ?? 0) + 1;
    return acc;
  }, {});

  const summaryParts = Object.entries(colorCounts).map(
    ([color, count]) => interpolate(Number(color) === 1 ? t('{count} 颗黑子', '{count} 颗黑子') : t('{count} 颗白子', '{count} 颗白子'), { count }),
  );

  const gtpList = positions.map((p) => toGTP(p.row, p.col)).join(', ');

  return (
    <Dialog
      open
      maxWidth="xs"
      fullWidth
      className="kiosk-game-side-dialog"
    >
      <DialogTitle
        sx={{
          color: 'warning.main',
          textAlign: 'center',
          fontSize: '1.5rem',
          pt: 2,
        }}
      >
        {t("请提走棋子", "请提走棋子")}</DialogTitle>

      <DialogContent sx={{ textAlign: 'center' }}>
        <Typography variant="h6" sx={{ color: '#fff', mb: 2 }}>
          {interpolate(t('请提走 {stones}', '请提走 {stones}'), { stones: summaryParts.join(t('、', '、')) })}
        </Typography>

        <Box
          sx={{
            bgcolor: 'rgba(255,255,255,0.08)',
            borderRadius: 2,
            px: 3,
            py: 2,
            mb: 2,
          }}
        >
          <Typography
            variant="body1"
            sx={{ color: 'grey.300', fontFamily: KIOSK_MONO, wordBreak: 'break-word' }}
          >
            {gtpList}
          </Typography>
        </Box>
      </DialogContent>

      {(onExit || (showSkip && onDismiss)) && (
        <DialogActions sx={{ justifyContent: 'center', gap: 1, pb: 2 }}>
          {onExit && (
            <Button variant="outlined" color="inherit" size="large" onClick={onExit}>
              {t('game:exit_game', '退出对局')}
            </Button>
          )}
          {showSkip && onDismiss && (
            <Button variant="outlined" color="warning" size="large" onClick={onDismiss}>
              {t("跳过", "跳过")}
            </Button>
          )}
        </DialogActions>
      )}
    </Dialog>
  );
};

export default CaptureGuide;
