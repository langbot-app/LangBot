import React from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './screen';
import './i18n';
import './style.css';

const root = createRoot(document.getElementById('root')!);
root.render(<React.StrictMode><App /></React.StrictMode>);
