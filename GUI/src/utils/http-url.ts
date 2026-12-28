export function getHttpUrl(value: unknown): string | undefined {
  if (typeof value !== 'string') return;

  try {
    const url = new URL(value);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return;
    return url.href;
  } catch {
    return;
  }
}
