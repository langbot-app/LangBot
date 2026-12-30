export function knowledgeErrorMessage(error: unknown): string {
  if (error instanceof TypeError) return '';
  if (error && typeof error === 'object') {
    const value = error as { msg?: string; message?: string };
    return (
      [value.msg, value.message].find(
        (message) => typeof message === 'string' && message.trim(),
      ) || ''
    );
  }
  return typeof error === 'string' ? error : '';
}
