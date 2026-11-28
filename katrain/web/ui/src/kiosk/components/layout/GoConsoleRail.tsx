import { useTranslation } from '../../../hooks/useTranslation';
import { KioskConsoleRail } from '../../shell/KioskConsoleRail';
import { GoBoardSvg } from '../../shell/GoBoardSvg';
import { GoHomeBoardPreview } from '../../shell/GoHomeBoardPreview';
import type { StatusCell } from '../../shell/KioskStatusCells';
import { useOptionalVision } from '../../context/VisionContext';
import { useOptionalGeometry } from '../../context/GeometryContext';

/**
 * 把 `VisionContext` / `GeometryContext` 接到共享外壳的左栏上 —— 替掉
 * `SmartBoardConsole.tsx`(它自己造了一套 322 + 2×20 外边距 = 362 的几何,
 * 右边只剩 662;规范要的是 296 + 16 + 680)。
 *
 * **壳是共享的,接线是围棋自己的**,所以拆成两个文件:`shell/KioskConsoleRail` 只认
 * props,四棋类同一份;本文件知道围棋盘上有摄像头、有标定、有 LED。
 *
 * 镜像预览保持空盘，同步行说明识别盘面尚未接入。
 */
export function GoConsoleRail({ syncLeft, syncRight, help = false, homePreview = false }: {
  syncLeft?: string;
  syncRight?: string;
  help?: boolean;
  homePreview?: boolean;
} = {}) {
  const { t } = useTranslation();
  const vision = useOptionalVision();
  const geometry = useOptionalGeometry();
  const cameraCell = (connected?: boolean | null): StatusCell => connected == null
    ? { label: t('Camera', '摄像头'), value: '—' }
    : { label: t('Camera', '摄像头'), value: connected ? t('Connected', '已连接') : t('Disconnected', '未连接'), tone: connected ? 'good' : 'bad' };
  const ledCell = (connected?: boolean | null): StatusCell => connected == null
    ? { label: 'LED', value: t('未确认', '未确认') }
    : { label: 'LED', value: connected ? t('Connected', '已连接') : t('Disconnected', '未连接'), tone: connected ? 'good' : 'warn' };
  const geometryCell = (phase?: string): StatusCell => {
    const label = t('Calibration', '标定');
    if (phase === undefined) return { label, value: '—' };
    if (phase === 'ready') return { label, value: t('已标定', '已标定'), tone: 'good' };
    if (phase === 'degraded' || phase === 'failed') return { label, value: t('异常', '异常'), tone: 'bad' };
    return { label, value: t('需校准', '需校准'), tone: 'warn' };
  };

  const statuses: readonly StatusCell[] = [
    cameraCell(vision?.visionStatus.cameraConnected),
    geometryCell(geometry?.status.phase),
    ledCell(vision?.visionStatus.ledConnected),
  ];

  const board = <GoBoardSvg muted={!homePreview} label={t("实体棋盘镜像:识别的盘面还没接进来", "实体棋盘镜像:识别的盘面还没接进来")} />;

  return (
    <KioskConsoleRail
      helpLabel={t('实体棋盘说明', '实体棋盘说明')}
      closeLabel={t('Got it', '知道了')}
      title={t("实体棋盘", "实体棋盘")}
      sub="Camera board"
      homeBoardFrame={homePreview}
      board={homePreview ? <GoHomeBoardPreview>{board}</GoHomeBoardPreview> : board}
      syncLeft={syncLeft ?? t("识别的盘面还没接进来", "识别的盘面还没接进来")}
      syncRight={syncRight ?? t("暂不可用", "暂不可用")}
      statuses={statuses}
      help={help ? t("这里展示实体棋盘与设备状态。识别盘面尚未接入时，预览显示空盘；摄像头、标定和 LED 的状态来自设备。", "这里展示实体棋盘与设备状态。识别盘面尚未接入时，预览显示空盘；摄像头、标定和 LED 的状态来自设备。") : undefined}
    />
  );
}
