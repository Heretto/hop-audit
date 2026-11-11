import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { of } from 'rxjs';
import { SitesService } from '../../sites/sites.service';
import { RunsService } from '../runs.service';
import { listItem } from '../testing';
import { HistoryPage } from './history-page';

const site = { mode: 'site' as const, sections: [], pages: [] };
const runs = [
  listItem({ id: 'r3', number: 3, scope: site, metrics: { score: 82, analyzed_at: 'x' } }),
  listItem({ id: 'r2', number: 2, scope: site, metrics: { score: 79, analyzed_at: 'x' } }),
  listItem({ id: 'r1', number: 1, status: 'failed', metrics: {} }),
  listItem({
    id: 'z1',
    site_id: 's2',
    site_name: 'Developer Portal',
    number: 6,
    status: 'running',
    progress: 61,
    metrics: {},
  }),
];
const comparison = {
  a: runs[1],
  b: runs[0],
  rows: [{ key: 'score', label: 'Site score', a: 79, b: 82, delta: 3, better: 'up' as const }],
  changed_pages: [{ url: 'u', path: '/authoring/x', page_id: 'p1', a: 67, b: 86, delta: 19 }],
};

describe('HistoryPage', () => {
  function render(siteId = 's1') {
    const service = { all: vi.fn(() => of(runs)), compare: vi.fn(() => of(comparison)) };
    TestBed.configureTestingModule({
      imports: [HistoryPage],
      providers: [
        provideRouter([]),
        { provide: RunsService, useValue: service },
        {
          provide: SitesService,
          useValue: {
            get: (id: string) =>
              of({ id, name: id === 's1' ? 'Heretto Help Center' : 'Developer Portal' }),
          },
        },
      ],
    });
    const fixture = TestBed.createComponent(HistoryPage);
    fixture.componentRef.setInput('site', siteId);
    fixture.detectChanges();
    TestBed.tick();
    fixture.detectChanges();
    return {
      fixture,
      page: fixture.componentInstance,
      service,
      el: fixture.nativeElement as HTMLElement,
    };
  }

  it("charts one site's whole-site scores and compares its latest two runs", () => {
    const { page, service, el } = render('s1');
    expect(page.points().map((p) => p.score)).toEqual([79, 82]);
    expect(page.selected()).toEqual(['r2', 'r3']);
    expect(service.compare).toHaveBeenCalledWith('r2', 'r3');
    expect(el.textContent).toContain('Compare #2 → #3');
    expect(el.textContent).toContain('/authoring/x');
    expect(el.textContent).toContain('Score over time');
  });

  it("lists only the site's own runs, named for the site, with a way back to it", () => {
    const { page, el } = render('s2');
    expect(page.rows()!.map((r) => r.id)).toEqual(['z1']);
    expect(page.points()).toEqual([]); // nothing analyzed yet
    expect(el.textContent).toContain('Running · 61%');
    expect(el.querySelector('h1')!.textContent).toBe('Audit history for Developer Portal');
    const back = el.querySelector('.back')!;
    expect(back.getAttribute('href')).toBe('/sites/s2');
    expect(back.textContent).toContain('Developer Portal');
    expect(el.querySelector('mat-select')).toBeNull(); // no site switcher
  });

  it('names issue hunts in the scope column', () => {
    const { page } = render();
    const scope = page.columns.find((c) => c.key === 'scope')!;
    expect(scope.value!(listItem({ mode: 'hunt', scope: site }))).toBe('Issue hunt · Whole site');
    expect(scope.value!(listItem({ scope: site }))).toBe('Whole site');
  });

  it('opens each run log from its row', () => {
    const { el } = render();
    const logs = [...el.querySelectorAll('a[aria-label="Run log"]')].map((a) =>
      a.getAttribute('href'),
    );
    expect(logs).toEqual(['/audits/r3/progress', '/audits/r2/progress', '/audits/r1/progress']);
    expect(el.querySelector('a[href="/audits/r3"][aria-label="Dashboard"]')).not.toBeNull();
  });

  it('only pairs analyzed runs of one site, earlier first', () => {
    const { page } = render();
    const [r3, r2, r1, z1] = runs;
    expect(page.canSelect(r1)).toBe(false); // failed
    expect(page.canSelect(z1)).toBe(false); // running
    page.selected.set([]);
    page.toggle(r3);
    page.toggle(r2);
    expect(page.selected()).toEqual(['r2', 'r3']);
    page.toggle(r3);
    expect(page.selected()).toEqual(['r2']);
  });

  it('formats compared values', () => {
    const { page } = render();
    expect(page.metric('tokens', 1_900_000)).toBe('1.90M');
    expect(page.metric('broken', 1234)).toBe('1,234');
    expect(page.metric('score', null)).toBe('—');
    expect(page.change('tokens', -100_000)).toBe('−100k');
    expect(page.change('flesch', 1.2)).toBe('+1.2');
    expect(page.change('score', null)).toBe('—');
  });
});
