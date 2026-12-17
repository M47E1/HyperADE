import { createScope } from './index';
import en from './scopes/commander.en';

export const { t, rich, useScope } = createScope(en, () => import('./scopes/commander.zh-CN').then(module => module.zhCN));
