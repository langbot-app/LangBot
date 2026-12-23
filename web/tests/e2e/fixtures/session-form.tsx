import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import DynamicFormComponent from '@/app/home/components/dynamic-form/DynamicFormComponent';
import type { IDynamicFormItemSchema } from '@/app/infra/entities/form/dynamic';
import '@/app/global.css';

// A plugin-style config that uses both session selector types.
const fields = [
  {
    id: 'bot',
    name: 'bot',
    type: 'bot-selector',
    label: { en_US: 'Bot' },
    default: '',
    required: false,
  },
  {
    id: 'notify',
    name: 'notify',
    type: 'session-selector',
    label: { en_US: 'Notify chat' },
    default: '',
    required: true,
    bot_field: 'bot',
  },
  {
    id: 'watch',
    name: 'watch',
    type: 'session-multi-selector',
    label: { en_US: 'Watched groups' },
    default: [],
    required: false,
    session_types: ['group'],
    allow_wildcard: true,
  },
] as IDynamicFormItemSchema[];

const initialValues = { bot: '', notify: 'person_legacy', watch: [] };

function Fixture() {
  const [saved, setSaved] = useState({});
  return (
    <main className="max-w-2xl p-8">
      <DynamicFormComponent
        itemConfigList={fields}
        initialValues={initialValues}
        onSubmit={setSaved}
      />
      <output data-testid="saved-values">{JSON.stringify(saved)}</output>
    </main>
  );
}

createRoot(document.getElementById('root')!).render(<Fixture />);
