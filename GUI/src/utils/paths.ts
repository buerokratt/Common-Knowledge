/**
 * CKB's base path ("/ckb"), taken from vite's `base` setting.
 *
 * The router has no basename: CKB's routes and links carry this prefix
 * themselves, so the shared menu (REACT_APP_MENU_JSON) can use the same full
 * paths (/ckb/agency) as every other module without them being doubled.
 */
export const CKB_BASE = import.meta.env.BASE_URL.replace(/\/$/, '');

/** Full in-app path: ckbPath('/agency/123') → '/ckb/agency/123'. */
export const ckbPath = (path: string): string => `${CKB_BASE}${path}`;
