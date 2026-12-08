import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Search, Users } from 'lucide-react'
import { useDeferredValue, type ReactNode } from 'react'
import { Link, useLocation, useParams, useSearchParams } from 'react-router'
import { api } from '../api/client'
import { PageHeading } from '../components/PageHeading'
import { PageState } from '../components/PageState'
import { Pagination } from '../components/Pagination'
import { CustomerProfilePage } from './CustomerProfilePage'
import {
  CrmBadge, CrmState, customerStatuses, initials,
} from '../features/crm/CrmElements'
import type { Customer } from '../features/crm/types'
import { formatNumber } from '../lib/format'
import type { Collection } from '../types/operations'
import '../features/crm/crm.css'

const pageSize = 10

const sortLabels = {
  name: 'ФИО', status: 'Статус', account_count: 'Число счетов', address: 'Адрес',
  tariff: 'Тариф', balance: 'Баланс', last_contact_at: 'Последнее обращение',
}

function CustomerLink({ customer, className, children, current }: {
  customer: Customer
  className?: string
  children: ReactNode
  current: boolean
}) {
  const { search } = useLocation()
  const filters = new URLSearchParams(search)
  for (const key of ['tab', 'account', 'history_offset', 'view']) filters.delete(key)
  return <Link className={className} to={{ pathname: '/customers/' + encodeURIComponent(customer.id), search: filters.toString() }}
    aria-current={current ? 'page' : undefined} preventScrollReset>{children}</Link>
}

export function CustomersPage() {
  const { customerId } = useParams()
  const [params, setParams] = useSearchParams()
  const search = params.get('q') ?? ''
  const q = useDeferredValue(search.trim())
  const statusParam = params.get('status') ?? ''
  const status = Object.hasOwn(customerStatuses, statusParam) ? statusParam : ''
  const sortParam = params.get('sort') ?? ''
  const sort = Object.hasOwn(sortLabels, sortParam) ? sortParam : 'name'
  const order = params.get('order') === 'desc' ? 'desc' : 'asc'
  const offsetParam = Number(params.get('offset'))
  const offset = Number.isSafeInteger(offsetParam) && offsetParam >= 0
    ? Math.floor(offsetParam / pageSize) * pageSize : 0
  const query = new URLSearchParams({
    limit: String(pageSize), offset: String(offset), sort,
    order,
  })
  if (q) query.set('q', q)
  if (status) query.set('status', status)
  const queryString = query.toString()

  const customers = useQuery({
    queryKey: ['customers', 'list', queryString],
    queryFn: ({ signal }) => api<Collection<Customer>>('/api/v1/customers?' + queryString, { signal }),
    placeholderData: keepPreviousData,
  })

  function update(changes: Record<string, string>, replace = false) {
    setParams((previous) => {
      const next = new URLSearchParams(previous)
      for (const [key, value] of Object.entries(changes)) {
        if (value) next.set(key, value)
        else next.delete(key)
      }
      return next
    }, { replace, preventScrollReset: true })
  }

  const filtersActive = Boolean(search || status)
  const selectedId = customerId ?? customers.data?.items[0]?.id
  return (
    <div className="crm-page">
      <PageHeading title="Клиенты" />
      <div className="crm-workbench crm-workbench-split" data-has-selection={Boolean(customerId)}>
        <section className="panel crm-list" aria-label="Клиентская база" aria-busy={customers.isFetching}>
          <div className="crm-catalog-heading">
            <h2>Каталог клиентов</h2>
            {customers.data && !customers.isError && <span className="crm-catalog-count" aria-label={'Клиентов: ' + formatNumber(customers.data.total)}>{formatNumber(customers.data.total)}</span>}
          </div>
          <div className="crm-toolbar">
            <label className="crm-search">
              <Search size={16} aria-hidden="true" />
              <input type="search" className="field" aria-label="Поиск клиентов" value={search}
                maxLength={200}
                onChange={(event) => update({ q: event.target.value, offset: '' }, true)}
                placeholder="ФИО, телефон, лицевой счёт" />
            </label>
            <select className="field crm-filter" aria-label="Статус клиента" value={status}
              onChange={(event) => update({ status: event.target.value, offset: '' })}>
              <option value="">Все статусы</option>
              {Object.entries(customerStatuses).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
            <select className="field crm-catalog-sort" aria-label="Сортировка клиентов" value={sort + ':' + order}
              onChange={(event) => { const [sortBy, order] = event.target.value.split(':'); update({ sort: sortBy, order, offset: '' }) }}>
              {Object.entries(sortLabels).flatMap(([id, label]) => [
                <option key={id + ':asc'} value={id + ':asc'}>{label} ↑</option>,
                <option key={id + ':desc'} value={id + ':desc'}>{label} ↓</option>,
              ])}
            </select>
            {filtersActive && (
              <button className="button button-ghost" onClick={() => update({ q: '', status: '', offset: '' })}>
                Сбросить
              </button>
            )}
            {!customers.isError && !!customers.data?.items.length && <Pagination {...customers.data} busy={customers.isPlaceholderData}
              setOffset={(next) => update({ offset: next ? String(next) : '' })} />}
          </div>

          {customers.isPending && <CrmState title="Загрузка клиентов…" />}
          {customers.isError && (
            <CrmState title="Не удалось загрузить клиентов" description="Проверьте соединение и повторите запрос." error>
              <button className="button" onClick={() => void customers.refetch()}>Повторить</button>
            </CrmState>
          )}
          {!customers.isError && customers.data && (
            customers.data.items.length ? (
              <ul className="crm-contact-list">
                {customers.data.items.map((customer) => (
                  <li key={customer.id} className={customer.id === selectedId ? 'crm-contact-selected' : undefined}>
                    <CustomerLink customer={customer} className="crm-contact" current={customer.id === selectedId}>
                      <span className="crm-avatar" aria-hidden="true">{initials(customer.full_name)}</span>
                      <span className="crm-contact-info"><strong>{customer.full_name}</strong><small>{customer.phone || 'Телефон не указан'}</small>
                        <small>{customer.primary_account ? 'Счёт ' + customer.primary_account.number : 'Без лицевого счёта'}{customer.account_count > 1 && ' · +' + (customer.account_count - 1)}</small></span>
                      <CrmBadge status={customer.status}>{customerStatuses[customer.status]}</CrmBadge>
                    </CustomerLink>
                  </li>
                ))}
              </ul>
            ) : (
              <CrmState title={offset > 0 ? 'На этой странице нет клиентов' : filtersActive ? 'Клиенты не найдены' : 'Клиентская база пока пуста'}
                description={filtersActive ? 'Уточните запрос или сбросьте фильтр.' : undefined}>
                <Users size={20} className="crm-empty-icon" aria-hidden="true" />
                {offset > 0 && <button className="button" onClick={() => update({ offset: '' })}>К первой странице</button>}
              </CrmState>
            )
          )}
        </section>
        <section className="crm-selection" aria-label="Карточка выбранного клиента">
          {selectedId ? <CustomerProfilePage key={selectedId} customerId={selectedId} /> : !customers.isPending && <PageState empty="Выберите клиента" />}
        </section>
      </div>
    </div>
  )
}
