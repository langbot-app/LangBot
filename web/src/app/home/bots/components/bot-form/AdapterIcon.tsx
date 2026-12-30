import { useState } from 'react';
import { Cable } from 'lucide-react';
import { cn } from '@/lib/utils';
import { backendClient } from '@/app/infra/http';

export default function AdapterIcon({
  name,
  className,
}: {
  name: string;
  className: string;
}) {
  const [failed, setFailed] = useState<string>();
  return failed === name ? (
    <Cable aria-hidden className={cn(className, 'p-1 text-muted-foreground')} />
  ) : (
    <img
      src={backendClient.getAdapterIconURL(name)}
      alt=""
      className={className}
      onError={() => setFailed(name)}
    />
  );
}
