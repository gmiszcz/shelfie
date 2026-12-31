import { useEffect, useMemo } from 'react';

import { useAgentAnchor } from '../agent-ui';
import { formatAuthors } from '../format';
import type { Book } from '../types';
import { BookCover } from '../ui';
import './LibraryHero.css';

interface Props {
  books: Book[];
  loading: boolean;
  onOpen: (book: Book) => void;
}

/** Default ambient colour (indigo, the app accent) when no cover colour is known. */
const DEFAULT_AMBIENT = '76 110 245';

/** A stable, pleasant colour per title: the fallback when a cover cannot be sampled. */
export function ambientFromTitle(title: string): string {
  let h = 0;
  for (let i = 0; i < title.length; i++) {
    h = (h * 31 + title.charCodeAt(i)) >>> 0;
  }
  const hue = h % 360;
  // HSL(hue, 55%, 50%) → RGB, so the value works inside rgb(var(--ambient-rgb) / a).
  const s = 0.55;
  const l = 0.5;
  const k = (n: number) => (n + hue / 30) % 12;
  const a = s * Math.min(l, 1 - l);
  const f = (n: number) => Math.round(255 * (l - a * Math.max(-1, Math.min(k(n) - 3, 9 - k(n), 1))));
  return `${f(0)} ${f(8)} ${f(4)}`;
}

/** The book to feature: the most recently started one still being read. */
export function pickCurrentBook(books: Book[]): Book | null {
  const reading = books.filter((b) => b.status === 'reading');
  if (reading.length === 0) return null;
  return [...reading].sort((a, b) => (b.started_on ?? '').localeCompare(a.started_on ?? ''))[0];
}

/** Average colour of a same-origin cover, or null (cross-origin canvases are tainted). */
function sampleCover(url: string): Promise<string | null> {
  return new Promise((resolve) => {
    if (!url.startsWith('/')) {
      resolve(null);
      return;
    }
    const img = new Image();
    img.onload = () => {
      try {
        const canvas = document.createElement('canvas');
        canvas.width = 8;
        canvas.height = 8;
        const ctx = canvas.getContext('2d');
        if (!ctx) return resolve(null);
        ctx.drawImage(img, 0, 0, 8, 8);
        const data = ctx.getImageData(0, 0, 8, 8).data;
        let r = 0;
        let g = 0;
        let b = 0;
        for (let i = 0; i < data.length; i += 4) {
          r += data[i];
          g += data[i + 1];
          b += data[i + 2];
        }
        const n = data.length / 4;
        // Lift very dark covers so the ambient light stays visible.
        const lift = (v: number) => Math.round(Math.min(255, (v / n) * 1.4 + 24));
        resolve(`${lift(r)} ${lift(g)} ${lift(b)}`);
      } catch {
        resolve(null);
      }
    };
    img.onerror = () => resolve(null);
    img.src = url;
  });
}

/**
 * The full-bleed hero at the top of the Library: the book being read right now (cover,
 * title, author, reading progress) — or, when nothing is being read, the size of the
 * library. It also sets the app-wide ambient colour (`--ambient-rgb`) from that cover,
 * so glass cards, shadows and glow across every tab match the hero.
 */
export function LibraryHero({ books, loading, onOpen }: Props) {
  const current = useMemo(() => pickCurrentBook(books), [books]);
  const alsoReading = books.filter((b) => b.status === 'reading' && b.id !== current?.id);
  const year = new Date().getFullYear();
  const finishedThisYear = books.filter(
    (b) => b.status === 'finished' && b.finished_on?.startsWith(String(year)),
  ).length;

  useEffect(() => {
    let cancelled = false;
    const root = document.documentElement;
    const fallback = current ? ambientFromTitle(current.title) : DEFAULT_AMBIENT;
    root.style.setProperty('--ambient-rgb', fallback);
    if (current?.cover_url) {
      void sampleCover(current.cover_url).then((rgb) => {
        if (!cancelled && rgb) root.style.setProperty('--ambient-rgb', rgb);
      });
    }
    return () => {
      cancelled = true;
    };
  }, [current]);

  useAgentAnchor({
    id: 'library.hero',
    kind: 'button',
    label: 'Currently reading',
    description:
      'The hero at the top of the library showing the book being read now. Invoke with ' +
      'action "open" to open that book.',
    tab: 'library',
    actions: ['open'],
    getState: () => (current ? { id: current.id, title: current.title } : null),
    invoke: () => {
      if (current) onOpen(current);
    },
  });

  const pages = current?.page_count ?? 0;
  const read = Math.min(current?.pages_read ?? 0, pages || Infinity);
  const pct = pages > 0 ? Math.round((read / pages) * 100) : null;

  return (
    <section
      className={`library-hero${current?.cover_url ? ' has-cover' : ''}`}
      aria-label={current ? 'Currently reading' : 'Library summary'}
      data-agent-anchor="library.hero"
    >
      <div className="library-hero-bg" aria-hidden="true">
        {current?.cover_url && <img src={current.cover_url} alt="" />}
      </div>

      {current ? (
        <button type="button" className="library-hero-inner" onClick={() => onOpen(current)}>
          <span className="library-hero-cover">
            <BookCover src={current.cover_url} title={current.title} size="fill" />
          </span>
          <span className="library-hero-text">
            <span className="library-hero-eyebrow">Currently reading</span>
            <span className="library-hero-title">{current.title}</span>
            {current.authors.length > 0 && (
              <span className="library-hero-author">{formatAuthors(current.authors)}</span>
            )}
            {pct != null && (
              <span className="library-hero-progress">
                <span
                  className="library-hero-track"
                  role="progressbar"
                  aria-valuenow={read}
                  aria-valuemin={0}
                  aria-valuemax={pages}
                  aria-label={`${read} of ${pages} pages`}
                >
                  <span className="library-hero-fill" style={{ width: `${pct}%` }} />
                </span>
                <span className="library-hero-meta">
                  {read} / {pages} pages · {pct}%
                </span>
              </span>
            )}
            {alsoReading.length > 0 && (
              <span className="library-hero-meta">
                Also reading: {alsoReading.map((b) => b.title).join(', ')}
              </span>
            )}
          </span>
        </button>
      ) : (
        <div className="library-hero-inner library-hero-inner--summary">
          <span className="library-hero-text">
            <span className="library-hero-eyebrow">Books in your library</span>
            <span className="library-hero-title">{loading ? '…' : books.length}</span>
            <span className="library-hero-meta">
              {books.length === 0
                ? 'Add your first book to start your shelf.'
                : `${finishedThisYear} finished in ${year} · nothing in progress`}
            </span>
          </span>
        </div>
      )}
    </section>
  );
}
