import './metric-bar.css'

export function MetricBar({ fraction, color, className }: { fraction: number; color?: string; className?: string }) {
  return <span className={className ? 'iris-metric-bar ' + className : 'iris-metric-bar'} aria-hidden="true">
    <span style={{ backgroundColor: color, width: (fraction * 100) + '%' }} />
  </span>
}
