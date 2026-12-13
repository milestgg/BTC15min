/** Small (i) icon with a hover / focus tooltip (CSS only). */
export function Info({ tip, align = 'center' }: { tip: string; align?: 'center' | 'left' | 'right' }) {
  return (
    <span className={`info info-${align}`} tabIndex={0} role="img" aria-label={tip} data-tip={tip}>
      i
    </span>
  );
}
