import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Typography } from '@mui/material';
import { useTranslation } from '../../../hooks/useTranslation';
import { rcToGtpLabel } from './BoardMismatchDialog';

interface Props {
  open: boolean;
  candidates: Array<[number, number]>; // vision [row, col]
  color: number; // 1 = Black, 2 = White
  boardSize: number;
  selected: [number, number] | null;
  onSelect: (candidate: [number, number]) => void;
  onConfirm: () => void;
  onResample: () => void;
  onExit?: () => void;
  pending?: boolean;
  error?: string | null;
}

const MoveConflictDialog = ({
  open,
  candidates,
  color,
  boardSize,
  selected,
  onSelect,
  onConfirm,
  onResample,
  onExit,
  pending = false,
  error = null,
}: Props) => {
  const { t } = useTranslation();
  const stoneLabel = color === 1
    ? t('Black Stone', '● 黑')
    : color === 2
      ? t('White Stone', '○ 白')
      : '';

  return (
    <Dialog open={open} maxWidth="xs" fullWidth className="kiosk-game-side-dialog">
      <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <DialogTitle sx={{ minWidth: 0 }}>
          {t('vision:move_conflict_title', '检测到多个候选落子')}
        </DialogTitle>
        {onExit && (
          <Button
            color="error"
            variant="outlined"
            sx={{ mt: 1, mr: 2, px: 1, flexShrink: 0, whiteSpace: 'nowrap', fontSize: '1rem', minHeight: 44 }}
            onClick={onExit}
          >
            {t('game:exit_game', '退出对局')}
          </Button>
        )}
      </Box>
      <DialogContent>
        {error && <Alert severity="error" sx={{ mb: 1 }}>{error}</Alert>}
        <Typography variant="body2">
          {t('vision:move_conflict_hint', '请核对实体棋盘并点选这一手的真实落点，或移开遮挡后重新识别。')}
        </Typography>
        <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, mt: 1.5 }}>
          {candidates.map(([row, col]) => {
            const label = rcToGtpLabel(row, col, boardSize);
            const isSelected = selected !== null && selected[0] === row && selected[1] === col;
            return (
              <Button
                key={`${row}-${col}`}
                type="button"
                variant={isSelected ? 'contained' : 'outlined'}
                aria-pressed={isSelected}
                disabled={pending}
                onClick={() => onSelect([row, col])}
                sx={{
                  minWidth: 104,
                  minHeight: 44,
                  fontWeight: 700,
                  borderColor: '#b66cf2',
                  ...(isSelected
                    ? { bgcolor: '#b66cf2', color: '#201329', '&:hover': { bgcolor: '#c486f1' } }
                    : { color: '#f0ccff', '&:hover': { borderColor: '#d9b0f5', bgcolor: '#4a365775' } }),
                }}
              >
                {stoneLabel ? `${stoneLabel} ${label}` : label}
              </Button>
            );
          })}
        </Box>
        {!selected && (
          <Typography variant="caption" sx={{ display: 'block', mt: 1, color: 'text.secondary' }}>
            {t('vision:move_conflict_select_hint', '请先选择一个候选点位')}
          </Typography>
        )}
      </DialogContent>
      <DialogActions sx={{ flexWrap: 'nowrap' }}>
        <Button variant="outlined" disabled={pending} onClick={onResample} sx={{ flex: 1 }}>
          {t('vision:resample', '重新识别')}
        </Button>
        <Button variant="contained" disabled={!selected || pending} onClick={onConfirm} sx={{ flex: 1 }}>
          {t('Confirm', '确认落子')}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default MoveConflictDialog;
