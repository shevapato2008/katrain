import { useState, useEffect, useCallback } from 'react';
import { Box, Typography, Grid, Card, CardActionArea, CircularProgress, Alert, Button, Chip, useTheme } from '@mui/material';
import { useParams, useNavigate, useLocation } from 'react-router-dom';
import { backToState } from '../hooks/useBackTo';
import { useTranslation } from '../../hooks/useTranslation';
import { useTsumegoProgress } from '../../context/TsumegoProgressContext';
import { loadErrorCopy } from './tsumegoUnits';
import { KioskPagebar } from '../shell/KioskPagebar';
import { apiFetch } from '../../utils/apiBase';

interface ProblemItem {
  id: string;
  category: string;
  hint: string;
}

const PAGE_SIZE = 50;

/**
 * Route: tsumego/:level/all — the "全部题目" flat list (kept from the old level page,
 * repurposed under /all). Uses the slim paginated endpoint (no board stones, so no MiniBoard)
 * with load-more. Each card's completion state is read from the unified useTsumegoProgress
 * source: green border = completed, orange = attempted-not-completed, gray = untouched.
 */
const TsumegoLevelPage = () => {
  const { level } = useParams<{ level: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const { t } = useTranslation();
  const { progress } = useTsumegoProgress();
  const theme = useTheme();
  const [problems, setProblems] = useState<ProblemItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const fetchPage = useCallback((pageNum: number, signal?: AbortSignal) => {
    const isFirst = pageNum === 1;
    if (isFirst) { setLoading(true); setError(null); setProblems([]); } else setLoadingMore(true);

    apiFetch(`/api/v1/tsumego/levels/${level}/problems?page=${pageNum}&page_size=${PAGE_SIZE}`, { signal })
      .then(res => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then(data => {
        const items: ProblemItem[] = data.items ?? [];
        setProblems(prev => isFirst ? items : [...prev, ...items]);
        setTotal(data.total ?? 0);
        setPage(pageNum);
      })
      .catch(err => {
        if (err.name !== 'AbortError') {
          setError(err.message);
        }
      })
      .finally(() => {
        if (isFirst) setLoading(false); else setLoadingMore(false);
      });
  }, [level]);

  useEffect(() => {
    const controller = new AbortController();
    fetchPage(1, controller.signal);
    return () => controller.abort();
  }, [level, fetchPage]);

  if (loading) {
    return (
      <Box sx={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '50vh' }}>
        <CircularProgress />
      </Box>
    );
  }

  if (error) {
    return (
      <Box sx={{ p: 2, display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 2, mt: 4 }}>
        <Alert severity="error">{`${loadErrorCopy(t, error).title} · ${loadErrorCopy(t, error).body}`}</Alert>
        <Button variant="outlined" onClick={() => { setError(null); fetchPage(1); }}>
          {t('Retry', '重试')}
        </Button>
      </Box>
    );
  }

  if (!loading && !error && problems.length === 0) {
    return (
      <Box sx={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 2, mt: 8 }}>
        <Typography variant="h6" color="text.secondary">{t('No problems for this level', '该难度暂无题目')}</Typography>
        <Button variant="outlined" onClick={() => navigate(`/kiosk/tsumego/${level}`)}>
          {t('Back', '返回')}
        </Button>
      </Box>
    );
  }

  const hasMore = problems.length < total;

  // Border color by completion state (D6).
  const borderFor = (id: string): string => {
    const entry = progress[id];
    if (entry?.completed) return theme.palette.primary.main;
    if (entry && entry.attempts > 0) return theme.palette.warning.main;
    return theme.palette.divider;
  };

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', height: '100%', overflow: 'hidden' }}>
      <KioskPagebar
        title={`${level?.toUpperCase()} ${t('tsumego:allProblems', '全部题目')}`}
        backLabel={t('Back', '返回')}
        onBack={() => navigate(`/kiosk/tsumego/${level}`)}
        sub={`${problems.length} / ${total} ${t('problems count', '道题目')}`}
      />
      <Box sx={{ flex: 1, overflow: 'auto', p: 2, pt: 1 }}>
        <Grid container spacing={2}>
          {problems.map((problem, idx) => (
            <Grid key={problem.id} size={{ xs: 6, sm: 4, md: 3 }}>
              <Card sx={{ bgcolor: 'background.paper', border: `2px solid ${borderFor(problem.id)}`, borderRadius: '12px', height: '100%', '&:hover': { bgcolor: 'var(--raise2)' } }}>
                <CardActionArea
                  onClick={() => navigate(`/kiosk/tsumego/problem/${problem.id}`, { state: backToState(location) })}
                  sx={{ p: 2, height: '100%', display: 'flex', flexDirection: 'column', alignItems: 'flex-start' }}
                >
                  <Typography variant="h6" sx={{ fontWeight: 600 }}>#{idx + 1}</Typography>
                  <Chip label={t(`tsumego:${problem.category}`, problem.category)} size="small" sx={{ mt: 0.5 }} />
                  {/* Always reserve one line for the hint (nbsp when absent), clamped to a
                      single line, so hinted and hint-less cards stay the same height. */}
                  <Typography variant="caption" noWrap sx={{ display: 'block', mt: 0.5, maxWidth: '100%', color: 'text.secondary' }}>
                    {problem.hint || ' '}
                  </Typography>
                </CardActionArea>
              </Card>
            </Grid>
          ))}
        </Grid>
        {hasMore && (
          <Box sx={{ display: 'flex', justifyContent: 'center', py: 3 }}>
            <Button
              variant="outlined"
              onClick={() => fetchPage(page + 1)}
              disabled={loadingMore}
              startIcon={loadingMore ? <CircularProgress size={16} /> : undefined}
            >
              {loadingMore ? t('Loading', '加载中...') : t('Load more', '加载更多')}
            </Button>
          </Box>
        )}
      </Box>
    </Box>
  );
};

export default TsumegoLevelPage;
