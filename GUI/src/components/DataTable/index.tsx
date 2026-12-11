import React, { CSSProperties, FC, ReactNode, useId, useState } from 'react';
import {
  ColumnDef,
  useReactTable,
  getCoreRowModel,
  flexRender,
  getSortedRowModel,
  SortingState,
  FilterFn,
  getFilteredRowModel,
  VisibilityState,
  getPaginationRowModel,
  PaginationState,
  TableMeta,
  Row,
  RowData,
  ColumnFiltersState,
  ColumnPinningState,
  RowSelectionState,
} from '@tanstack/react-table';
import { RankingInfo, rankItem } from '@tanstack/match-sorter-utils';
import {
  MdUnfoldMore,
  MdExpandMore,
  MdExpandLess,
  MdOutlineEast,
  MdOutlineWest,
} from 'react-icons/md';
import clsx from 'clsx';
import { Link, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { Icon, Track, Button } from 'components';
import Filter from './Filter';
import './DataTable.scss';

const PAGE_SIZE_OPTIONS = [10, 20, 30, 40, 50];

// Reads the `page` (1-based) and `pageSize` URL params that this table writes,
// so a server-side table keeps its page and page size across a refresh.
export const getPaginationFromSearchParams = (
  searchParams: URLSearchParams
): PaginationState => {
  const page = Number(searchParams.get('page'));
  const pageSize = Number(searchParams.get('pageSize'));
  return {
    pageIndex: Number.isInteger(page) && page > 0 ? page - 1 : 0,
    pageSize: PAGE_SIZE_OPTIONS.includes(pageSize)
      ? pageSize
      : PAGE_SIZE_OPTIONS[0],
  };
};

export type MultiselectAction = {
  label: string;
  onClick: (selectedRows: Row<any>[]) => void;
  icon?: ReactNode;
  variant?: 'primary' | 'secondary' | 'danger' | 'bulk_action';
};

type DataTableProps = {
  data: any;
  columns: ColumnDef<any, any>[];
  tableBodyPrefix?: ReactNode;
  isClientSide?: boolean;
  sortable?: boolean;
  filterable?: boolean;
  pagination?: PaginationState;
  sorting?: SortingState;
  columnFilters?: ColumnFiltersState;
  columnPinning?: ColumnPinningState;
  setPagination?: (state: PaginationState) => void;
  setSorting?: (state: SortingState) => void;
  setFiltering?: (state: ColumnFiltersState) => void;
  globalFilter?: string;
  setGlobalFilter?: React.Dispatch<React.SetStateAction<string>>;
  columnVisibility?: VisibilityState;
  setColumnVisibility?: React.Dispatch<React.SetStateAction<VisibilityState>>;
  disableHead?: boolean;
  pagesCount?: number;
  meta?: TableMeta<any>;
  selectedRow?: (row: Row<any>) => boolean;
  multiselectActions?: MultiselectAction[];
  enableRowSelection?: boolean;
  rowSelection?: RowSelectionState;
  setRowSelection?: (state: RowSelectionState) => void;
};

type ColumnMeta = {
  meta: {
    size: number | string;
    sticky: 'left' | 'right';
  };
};

type CustomColumnDef = ColumnDef<any> & ColumnMeta;

declare module '@tanstack/table-core' {
  interface FilterFns {
    fuzzy: FilterFn<unknown>;
  }

  interface FilterMeta {
    itemRank: RankingInfo;
  }
}

declare module '@tanstack/react-table' {
  interface TableMeta<TData extends RowData> {
    getRowStyles: (row: Row<TData>) => CSSProperties;
  }
  class Column<TData extends RowData> {
    columnDef: CustomColumnDef;
  }
}

const fuzzyFilter: FilterFn<any> = (row, columnId, value, addMeta) => {
  const itemRank = rankItem(row.getValue(columnId), value);
  addMeta({
    itemRank,
  });
  return itemRank.passed;
};

const DataTable: FC<DataTableProps> = ({
  data,
  columns,
  isClientSide = true,
  tableBodyPrefix,
  sortable,
  filterable,
  pagination,
  sorting,
  columnFilters,
  columnPinning,
  setPagination,
  setSorting,
  setFiltering,
  globalFilter,
  setGlobalFilter,
  columnVisibility,
  setColumnVisibility,
  disableHead,
  pagesCount,
  meta,
  selectedRow,
  multiselectActions,
  enableRowSelection = false,
  rowSelection: externalRowSelection,
  setRowSelection: externalSetRowSelection,
}) => {
  const id = useId();
  const { t } = useTranslation();
  const [searchParams, setSearchParams] = useSearchParams();
  const [internalRowSelection, setInternalRowSelection] = useState<RowSelectionState>({});
  
  // Use external rowSelection if provided, otherwise use internal
  const rowSelection = externalRowSelection ?? internalRowSelection;
  const setRowSelection = externalSetRowSelection ?? setInternalRowSelection;
  
  const table = useReactTable({
    data,
    columns,
    filterFns: {
      fuzzy: fuzzyFilter,
    },
    state: {
      sorting,
      globalFilter,
      columnPinning: columnPinning ?? {
        left: [],
        right: [],
      },
      columnVisibility,
      rowSelection,
      ...{ pagination },
      ...{ columnFilters },
    },
    enableColumnPinning: columnPinning != undefined ? true : false,
    enableRowSelection: enableRowSelection,
    onRowSelectionChange: setRowSelection,
    meta,
    onColumnFiltersChange: (updater) => {
      if (typeof updater !== 'function') return;
      setFiltering?.(updater(table.getState().columnFilters));
    },
    onGlobalFilterChange: setGlobalFilter,
    onColumnVisibilityChange: setColumnVisibility,
    globalFilterFn: fuzzyFilter,
    onSortingChange: (updater) => {
      if (typeof updater !== 'function') return;
      setSorting?.(updater(table.getState().sorting));
    },
    onPaginationChange: (updater) => {
      if (typeof updater !== 'function') return;
      setPagination?.(updater(table.getState().pagination));
    },
    getCoreRowModel: getCoreRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    ...(pagination && { getPaginationRowModel: getPaginationRowModel() }),
    ...(sortable && { getSortedRowModel: getSortedRowModel() }),
    manualPagination: isClientSide ? undefined : true,
    manualFiltering: isClientSide ? undefined : true,
    manualSorting: isClientSide ? undefined : true,
    pageCount: isClientSide ? undefined : pagesCount,
  });

  const getShownPageIndexes = () => {
    if (!table.getState().pagination) return [];

    const pageOffset = 2;
    const currentPage = table.getState().pagination.pageIndex;
    const startPage = Math.max(0, currentPage - pageOffset);
    const endPage = Math.min(
      table.getPageCount() - 1,
      currentPage + pageOffset
    );
    const pages = [];
    for (let i = startPage; i <= endPage; i++) {
      pages.push(i);
    }
    return pages;
  };
  const pageIndexes = getShownPageIndexes();

  const searchParamsWithoutPage = new URLSearchParams(searchParams);
  searchParamsWithoutPage.delete('page');

  const selectedRows = table.getSelectedRowModel().rows;
  const selectedCount = selectedRows.length;

  return (
    <>
      {enableRowSelection && selectedCount > 0 && multiselectActions && (
        <div className="data-table__selection-bar">
          <div className="data-table__selection-info">
            <span className="data-table__selection-count">
              {selectedCount} {selectedCount === 1 ? t('global.rowSelected') : t('global.rowsSelected')}
            </span>
          </div>
          <div className="data-table__selection-actions">
            {multiselectActions.map((action, index) => (
              <Button
                key={index}
                appearance={action.variant as any || 'primary'}
                onClick={() => action.onClick(selectedRows)}
              >
                {action.icon && <span className="data-table__action-icon">{action.icon}</span>}
                {action.label}
              </Button>
            ))}
          </div>
        </div>
      )}
      <div className="data-table__scrollWrapper">
        <table className="data-table">
          {!disableHead && (
            <thead>
              {table.getHeaderGroups().map((headerGroup) => (
                <tr key={headerGroup.id}>
                  {headerGroup.headers.map((header) => (
                    <th
                      key={header.id}
                      style={{
                        width: header.column.columnDef.meta?.size,
                        position: 'sticky',
                        top: 0,
                        left:
                          header.column.columnDef.meta?.sticky === 'left'
                            ? `${header.column.getAfter('left') * 0.675}px`
                            : undefined,
                        right:
                          header.column.columnDef.meta?.sticky === 'right'
                            ? `${header.column.getAfter('right') * 0.675}px`
                            : undefined,
                        backgroundColor: 'white',
                        zIndex: header.column.columnDef.meta?.sticky ? 3 : 2,
                      }}
                    >
                      {header.isPlaceholder ? null : (
                        <Track gap={8}>
                          {sortable && header.column.getCanSort() && (
                            <button
                              onClick={header.column.getToggleSortingHandler()}
                            >
                              {{
                                asc: (
                                  <Icon
                                    icon={<MdExpandLess fontSize={20} />}
                                    size="medium"
                                  />
                                ),
                                desc: (
                                  <Icon
                                    icon={<MdExpandMore fontSize={20} />}
                                    size="medium"
                                  />
                                ),
                              }[header.column.getIsSorted() as string] ?? (
                                <Icon
                                  icon={<MdUnfoldMore fontSize={22} />}
                                  size="medium"
                                />
                              )}
                            </button>
                          )}
                          {flexRender(
                            header.column.columnDef.header,
                            header.getContext()
                          )}
                          {filterable && header.column.getCanFilter() && (
                            <Filter column={header.column} table={table} />
                          )}
                        </Track>
                      )}
                    </th>
                  ))}
                </tr>
              ))}
            </thead>
          )}
          <tbody>
            {tableBodyPrefix}
            {table.getRowModel().rows.map((row) => (
              <tr
                key={row.id}
                style={table.options.meta?.getRowStyles(row)}
                className={selectedRow?.(row) ? 'highlighted' : 'default'}
              >
                {row.getVisibleCells().map((cell) => (
                  <td
                    key={cell.id}
                    className={selectedRow?.(row) ? 'highlighted' : 'default'}
                    style={{
                      position: cell.column.columnDef.meta?.sticky
                        ? 'sticky'
                        : undefined,
                      left:
                        cell.column.columnDef.meta?.sticky === 'left'
                          ? `${cell.column.getAfter('left') * 0.675}px`
                          : undefined,
                      right:
                        cell.column.columnDef.meta?.sticky === 'right'
                          ? `${cell.column.getAfter('right') * 0.675}px`
                          : undefined,
                      zIndex: cell.column.columnDef.meta?.sticky ? 1 : 0,
                    }}
                  >
                    {flexRender(cell.column.columnDef.cell, cell.getContext())}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {pagination && (
        <div className="data-table__pagination-wrapper">
          {table.getPageCount() * table.getState().pagination.pageSize >
            table.getState().pagination.pageSize && (
            <div className="data-table__pagination">
              <button
                className="previous"
                onClick={() => {
                  table.previousPage();
                  setSearchParams((params) => {
                    params.set(
                      'page',
                      String(Number(searchParams.get('page') ?? '1') - 1)
                    );
                    return params;
                  });
                }}
                disabled={!table.getCanPreviousPage()}
              >
                <MdOutlineWest />
              </button>
              <nav
                role="navigation"
                aria-label={t('global.paginationNavigation') ?? ''}
              >
                <ul className="links">
                  {pageIndexes[0] > 0 && (
                    <>
                      <li key={`${id}-0`}>
                        <Link
                          to={`?page=1&${searchParamsWithoutPage.toString()}`}
                          onClick={() => {
                            table.setPageIndex(0);
                            setSearchParams((params) => {
                              params.set('page', '1');
                              return params;
                            });
                          }}
                          aria-label={t('global.gotoPage') + 0}
                          aria-current={
                            table.getState().pagination.pageIndex === 0
                          }
                        >
                          1
                        </Link>
                      </li>
                      {pageIndexes[0] > 1 && <li>...</li>}
                    </>
                  )}
                  {pageIndexes.map((index) => (
                    <li
                      key={`${id}-${index}`}
                      className={clsx({
                        active: table.getState().pagination.pageIndex === index,
                      })}
                    >
                      <Link
                        to={`?page=${
                          index + 1
                        }&${searchParamsWithoutPage.toString()}`}
                        onClick={() => table.setPageIndex(index)}
                        aria-label={t('global.gotoPage') + index}
                        aria-current={
                          table.getState().pagination.pageIndex === index
                        }
                      >
                        {index + 1}
                      </Link>
                    </li>
                  ))}
                  {pageIndexes[pageIndexes.length - 1] <
                    table.getPageCount() - 1 && (
                    <>
                      {pageIndexes[pageIndexes.length - 1] <
                        table.getPageCount() - 2 && <li>...</li>}
                      <li key={`${id}-${table.getPageCount() - 1}`}>
                        <Link
                          to={`?page=${table.getPageCount()}&${searchParamsWithoutPage.toString()}`}
                          onClick={() => {
                            table.setPageIndex(table.getPageCount() - 1);
                            setSearchParams((params) => {
                              params.set('page', '' + table.getPageCount());
                              return params;
                            });
                          }}
                          aria-label={
                            t('global.gotoPage') + (table.getPageCount() - 1)
                          }
                          aria-current={
                            table.getState().pagination.pageIndex ===
                            table.getPageCount() - 1
                          }
                        >
                          {table.getPageCount()}
                        </Link>
                      </li>
                    </>
                  )}
                </ul>
              </nav>
              <button
                className="next"
                onClick={() => {
                  table.nextPage();
                  setSearchParams((params) => {
                    params.set(
                      'page',
                      String(Number(searchParams.get('page') ?? '1') + 1)
                    );
                    return params;
                  });
                }}
                disabled={!table.getCanNextPage()}
              >
                <MdOutlineEast />
              </button>
            </div>
          )}
          <div className="data-table__page-size">
            <label htmlFor={id}>{t('global.resultCount')}</label>
            <select
              id={id}
              value={table.getState().pagination.pageSize}
              onChange={(e) => {
                const pageSize = Number(e.target.value);
                table.setPagination({ pageIndex: 0, pageSize });
                setSearchParams(
                  (params) => {
                    params.set('page', '1');
                    params.set('pageSize', String(pageSize));
                    return params;
                  },
                  { replace: true }
                );
              }}
            >
              {PAGE_SIZE_OPTIONS.map((pageSize) => (
                <option key={pageSize} value={pageSize}>
                  {pageSize}
                </option>
              ))}
            </select>
          </div>
        </div>
      )}
    </>
  );
};

export default DataTable;