import type { ReportTierPresentation } from './reportModel';
import './reportCardProgress.css';

export function ReportCardProgress({ report }: { report: ReportTierPresentation }) {
  if (report.status !== 'running') return null;
  const percent = report.total > 0 ? report.analyzed / report.total * 100 : 0;
  return <span aria-hidden="true" className="report-card-progress" style={{ width: `${percent}%` }} />;
}
