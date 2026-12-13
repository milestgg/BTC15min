import type {
  IChartApi,
  ISeriesApi,
  ISeriesPrimitive,
  ISeriesPrimitivePaneRenderer,
  ISeriesPrimitivePaneView,
  SeriesAttachedParameter,
  SeriesType,
  Time,
} from 'lightweight-charts';

export interface BandRect {
  /** chart-time (already tz-shifted) of left edge; null = from left edge of the pane */
  t0: number | null;
  /** chart-time of right edge; null = to right edge of the pane */
  t1: number | null;
  p0: number;
  p1: number;
  fill: string;
  stroke?: string;
  dash?: number[];
  label?: string;
  labelColor?: string;
}

/** Series primitive drawing shaded rectangles (S/R bands, FVGs) in price/time space. */
export class BandsPrimitive implements ISeriesPrimitive<Time> {
  private chart: IChartApi | null = null;
  private series: ISeriesApi<SeriesType> | null = null;
  private requestUpdate: (() => void) | null = null;
  private rects: BandRect[] = [];

  private view: ISeriesPrimitivePaneView = {
    zOrder: () => 'bottom',
    renderer: (): ISeriesPrimitivePaneRenderer => ({
      draw: (target) => {
        const chart = this.chart;
        const series = this.series;
        if (!chart || !series || this.rects.length === 0) return;
        const ts = chart.timeScale();
        const vr = ts.getVisibleRange();
        target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
          ctx.save();
          ctx.font = '10px ui-monospace, Consolas, monospace';
          ctx.textBaseline = 'top';
          for (const r of this.rects) {
            const y0 = series.priceToCoordinate(r.p0);
            const y1 = series.priceToCoordinate(r.p1);
            if (y0 === null || y1 === null) continue;
            let x0 = 0;
            if (r.t0 !== null) {
              const c = ts.timeToCoordinate(r.t0 as Time);
              if (c !== null) x0 = c;
              else if (vr && r.t0 > (vr.to as number)) continue; // starts after visible range
              // else: before visible range -> clamp to 0
            }
            let x1 = mediaSize.width;
            if (r.t1 !== null) {
              const c = ts.timeToCoordinate(r.t1 as Time);
              if (c !== null) x1 = c;
              else if (vr && r.t1 < (vr.from as number)) continue;
            }
            if (x1 <= x0) continue;
            const top = Math.min(y0, y1);
            const h = Math.max(1, Math.abs(y1 - y0));
            ctx.fillStyle = r.fill;
            ctx.fillRect(x0, top, x1 - x0, h);
            if (r.stroke) {
              ctx.strokeStyle = r.stroke;
              ctx.lineWidth = 1;
              ctx.setLineDash(r.dash ?? []);
              ctx.strokeRect(x0 + 0.5, top + 0.5, x1 - x0 - 1, h - 1);
              ctx.setLineDash([]);
            }
            if (r.label) {
              ctx.fillStyle = r.labelColor ?? '#9aa4b8';
              ctx.fillText(r.label, Math.max(x0, 0) + 4, top + 2);
            }
          }
          ctx.restore();
        });
      },
    }),
  };

  attached(p: SeriesAttachedParameter<Time, SeriesType>): void {
    this.chart = p.chart as IChartApi;
    this.series = p.series;
    this.requestUpdate = p.requestUpdate;
  }

  detached(): void {
    this.chart = null;
    this.series = null;
    this.requestUpdate = null;
  }

  paneViews(): readonly ISeriesPrimitivePaneView[] {
    return [this.view];
  }

  setRects(rects: BandRect[]): void {
    this.rects = rects;
    this.requestUpdate?.();
  }
}
