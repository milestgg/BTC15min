import type { ReactNode } from 'react';
import { clamp, DASH, isNum } from '../format';

export function Card({ title, right, children, className = '', bodyClass = 'card-b' }: { title?: ReactNode; right?: ReactNode; children: ReactNode; className?: string; bodyClass?: string }) {
  return (
    <section className={`card ${className}`}>
      {title !== undefined && (
        <div className="card-h">
          <span>{title}</span>
          <span className="spacer" />
          {right}
        </div>
      )}
      <div className={bodyClass}>{children}</div>
    </section>
  );
}

export function Bar({ value, max = 100, color = 'var(--blue)', thick = false }: { value: number | null | undefined; max?: number; color?: string; thick?: boolean }) {
  const pct = isNum(value) ? clamp((value / max) * 100, 0, 100) : 0;
  return (
    <div className={`bar ${thick ? 'thick' : ''}`}>
      <i style={{ width: `${pct}%`, background: color }} />
    </div>
  );
}

export function scoreColor(score: number | null | undefined): string {
  if (!isNum(score)) return 'var(--text-faint)';
  if (score >= 75) return 'var(--green)';
  if (score >= 60) return '#7cc5a8';
  if (score >= 40) return 'var(--amber)';
  return 'var(--text-dim)';
}

export function Dot({ kind }: { kind: 'ok' | 'bad' | 'warn' | 'off' }) {
  return <span className={`dot ${kind === 'off' ? '' : kind}`} />;
}

export function KV({ k, v, title }: { k: ReactNode; v: ReactNode; title?: string }) {
  return (
    <>
      <span className="k" title={title}>{k}</span>
      <span className="v">{v ?? DASH}</span>
    </>
  );
}

export function Empty({ children = 'No data' }: { children?: ReactNode }) {
  return <div className="muted small" style={{ padding: '6px 2px' }}>{children}</div>;
}

/** Semicircle gauge 0-100. */
export function Gauge({ value, label, color }: { value: number | null | undefined; label: string; color: string }) {
  const v = isNum(value) ? clamp(value, 0, 100) : 0;
  const r = 52;
  const cx = 70;
  const cy = 66;
  const ang = Math.PI * (1 - v / 100);
  const x = cx + r * Math.cos(ang);
  const y = cy - r * Math.sin(ang);
  const arc = (a0: number, a1: number) => {
    const x0 = cx + r * Math.cos(a0), y0 = cy - r * Math.sin(a0), x1 = cx + r * Math.cos(a1), y1 = cy - r * Math.sin(a1);
    return `M${x0},${y0} A${r},${r} 0 0 1 ${x1},${y1}`;
  };
  return (
    <svg width="140" height="82" viewBox="0 0 140 82" role="img" aria-label={label}>
      <path d={arc(Math.PI, 0)} stroke="var(--bg-3)" strokeWidth="10" fill="none" strokeLinecap="round" />
      {v > 0 && <path d={arc(Math.PI, ang)} stroke={color} strokeWidth="10" fill="none" strokeLinecap="round" />}
      {[40, 60, 75, 90].map((t) => {
        const a = Math.PI * (1 - t / 100);
        return <line key={t} x1={cx + (r - 8) * Math.cos(a)} y1={cy - (r - 8) * Math.sin(a)} x2={cx + (r + 8) * Math.cos(a)} y2={cy - (r + 8) * Math.sin(a)} stroke="var(--bg)" strokeWidth="1.5" />;
      })}
      {isNum(value) && <circle cx={x} cy={y} r="3" fill="#fff" />}
      <text x={cx} y={cy - 4} textAnchor="middle" fontSize="24" fontWeight="700" fill="var(--text)" fontFamily="var(--mono)">
        {isNum(value) ? value.toFixed(0) : DASH}
      </text>
      <text x={cx} y={cy + 12} textAnchor="middle" fontSize="10" fill="var(--text-dim)">{label}</text>
    </svg>
  );
}
