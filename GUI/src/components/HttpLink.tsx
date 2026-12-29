import type { PropsWithChildren } from 'react';
import { getHttpUrl } from 'utils/http-url';
import Tooltip from './Tooltip';

type HttpLinkProps = PropsWithChildren<{ url?: string; className?: string }>;

export default function HttpLink({ url, className, children }: HttpLinkProps) {
  const href = getHttpUrl(url);
  return (
    <Tooltip content={url}>
      {href ? (
        <a
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          className={className}
          style={{ textDecoration: 'underline', color: '#005AA3' }}
        >
          {children}
        </a>
      ) : (
        <span className={className}>{children}</span>
      )}
    </Tooltip>
  );
}
