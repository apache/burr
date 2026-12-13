/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */

import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from 'react-query';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import { ApiError } from '../../api/core/ApiError';
import { DefaultService } from '../../api/services/DefaultService';
import { AppList } from './AppList';

afterEach(() => vi.restoreAllMocks());

const Location = () => <div data-testid="location">{useLocation().search}</div>;

const renderAt = (url: string) =>
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route
            path="/project/:projectId/:partitionKey"
            element={
              <>
                <AppList />
                <Location />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );

const rejectWith = (status: number, detail: string) =>
  vi.spyOn(DefaultService, 'getAppsApiV0ProjectIdPartitionKeyAppsGet').mockImplementation(() => {
    throw new ApiError(
      { method: 'GET', url: '/api/v0/{project_id}/{partition_key}/apps' },
      { url: '', ok: false, status, statusText: 'Bad Request', body: { detail } },
      'Bad Request'
    );
  });

test('a rejected tag filter shows the reason and can still be cleared', async () => {
  rejectWith(400, 'Tag filters must be written as name:value, got "env".');
  renderAt('/project/p/__none__?tag=env');

  expect(await screen.findByText(/must be written as name:value/)).toBeTruthy();
  fireEvent.click(screen.getByText('Clear'));
  expect(screen.getByTestId('location').textContent).toBe('');
});

test('an error without tag filters still says the apps could not be loaded', async () => {
  rejectWith(500, 'boom');
  renderAt('/project/p/__none__');

  expect(await screen.findByText(/Error loading apps/)).toBeTruthy();
  expect(screen.queryByText('Clear')).toBeNull();
});
