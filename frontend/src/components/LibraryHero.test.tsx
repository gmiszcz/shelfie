import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { _resetRegistry, getAnchor } from '../agent-ui/registry';
import { LibraryHero, ambientFromTitle, pickCurrentBook } from './LibraryHero';
import { makeBook } from './testHelpers';

afterEach(() => {
  cleanup();
  _resetRegistry();
  document.documentElement.style.removeProperty('--ambient-rgb');
});

describe('pickCurrentBook', () => {
  it('returns the most recently started book still being read', () => {
    const books = [
      makeBook({ id: 1, status: 'reading', started_on: '2026-01-01' }),
      makeBook({ id: 2, status: 'reading', started_on: '2026-03-01' }),
      makeBook({ id: 3, status: 'finished', started_on: '2026-05-01' }),
    ];
    expect(pickCurrentBook(books)?.id).toBe(2);
  });

  it('returns null when nothing is being read', () => {
    expect(pickCurrentBook([makeBook({ status: 'want' })])).toBeNull();
  });
});

describe('ambientFromTitle', () => {
  it('is a stable "r g b" triple per title', () => {
    const a = ambientFromTitle('Solaris');
    expect(a).toMatch(/^\d{1,3} \d{1,3} \d{1,3}$/);
    expect(ambientFromTitle('Solaris')).toBe(a);
  });
});

describe('LibraryHero', () => {
  it('features the current book with its progress and opens it on click', () => {
    const book = makeBook({ id: 7, title: 'Krew elfów', status: 'reading', page_count: 200, pages_read: 50 });
    const onOpen = vi.fn();
    render(<LibraryHero books={[book]} loading={false} onOpen={onOpen} />);

    expect(screen.getByText('Currently reading')).toBeTruthy();
    expect(screen.getByText('50 / 200 pages · 25%')).toBeTruthy();
    fireEvent.click(screen.getByRole('button'));
    expect(onOpen).toHaveBeenCalledWith(book);
    expect(document.documentElement.style.getPropertyValue('--ambient-rgb')).toBe(
      ambientFromTitle('Krew elfów'),
    );
  });

  it('shows the library size when nothing is being read', () => {
    render(
      <LibraryHero books={[makeBook({ id: 1 }), makeBook({ id: 2 })]} loading={false} onOpen={vi.fn()} />,
    );
    expect(screen.getByText('Books in your library')).toBeTruthy();
    expect(screen.getByText('2')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('registers the library.hero anchor whose "open" opens the current book', async () => {
    const book = makeBook({ id: 9, status: 'reading' });
    const onOpen = vi.fn();
    render(<LibraryHero books={[book]} loading={false} onOpen={onOpen} />);
    const anchor = getAnchor('library.hero');
    expect(anchor).toBeTruthy();
    await anchor!.invoke?.('open', {});
    expect(onOpen).toHaveBeenCalledWith(book);
  });
});
