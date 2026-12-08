import { createRoot } from 'react-dom/client';
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { Layout } from './components/Layout';
import { ArtExportPage, BatchListPage } from './pages/BatchListPage';
import { HomePage } from './pages/HomePage';
import { MergeNewPage } from './pages/MergeNewPage';
import { MergeListPage } from './pages/MergeListPage';
import { MergeDetailPage } from './pages/MergeDetailPage';
import { ChannelLedgerPage } from './pages/ChannelLedgerPage';
import { ImageTriagePage } from './pages/ImageTriagePage';
import { PipelineDetailPage } from './pages/PipelineDetailPage';
import { ProjectRulesPage } from './pages/ProjectRulesPage';
import { QAApprovalPage } from './pages/QAApprovalPage';
import { SystemSettingsPage } from './pages/SystemSettingsPage';
import { TextExportPage, TextTranslationPage } from './pages/TextTranslationPage';
import './styles.css';

createRoot(document.getElementById('root')!).render(<BrowserRouter><Routes><Route element={<Layout />}>
  <Route index element={<HomePage />} />
  <Route path="workflows" element={<Navigate to="/workflows/art" replace />} />
  <Route path="workflows/merge" element={<MergeListPage />} />
  <Route path="workflows/merge/new" element={<MergeNewPage />} />
  <Route path="workflows/merge/ledger" element={<ChannelLedgerPage />} />
  <Route path="workflows/merge/:id" element={<MergeDetailPage />} />
  <Route path="workflows/art" element={<BatchListPage />} />
  <Route path="workflows/art/new" element={<ArtExportPage />} />
  <Route path="workflows/text" element={<TextTranslationPage />} />
  <Route path="workflows/text/new" element={<TextExportPage />} />
  <Route path="text-translation" element={<Navigate to="/workflows/text" replace />} />
  <Route path="batches/:id" element={<PipelineDetailPage />} />
  <Route path="batches/:id/triage" element={<ImageTriagePage />} />
  <Route path="batches/:id/qa" element={<QAApprovalPage />} />
  <Route path="settings" element={<ProjectRulesPage />} />
  <Route path="system-settings" element={<SystemSettingsPage />} />
  <Route path="*" element={<p>页面不存在。请从左侧导航返回工作区。</p>} />
</Route></Routes></BrowserRouter>);
