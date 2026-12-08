import { ChevronLeft, ChevronRight } from 'lucide-react'
import { Button } from './ui/button'

export function Pagination({ offset, limit, total, setOffset, busy = false }: {
  offset: number; limit: number; total: number; setOffset: (value: number) => void; busy?: boolean
}) {
  return <nav className="pagination" aria-label="Страницы списка">
    <span aria-live="polite">{offset + 1}–{Math.min(offset + limit, total)} из {total}</span>
    <div className="actions">
      <Button aria-label="Предыдущая страница" className="icon-button" disabled={busy || offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}><ChevronLeft size={15} aria-hidden="true" /></Button>
      <Button aria-label="Следующая страница" className="icon-button" disabled={busy || offset + limit >= total} onClick={() => setOffset(offset + limit)}><ChevronRight size={15} aria-hidden="true" /></Button>
    </div>
  </nav>
}
