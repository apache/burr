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

import { QueryClient } from 'react-query';
import appViewSource from './components/routes/app/AppView.tsx?raw';
import annotationsSource from './components/routes/app/AnnotationsView.tsx?raw';
import stepListSource from './components/routes/app/StepList.tsx?raw';
import { partitionIdentityTag, partitionQueryArgs } from './partitionIdentity';

describe('project-scoped React Query keys', () => {
  it('scopes AppView steps and annotations by projectId', () => {
    const appView = appViewSource;
    expect(appView).toContain("['steps', projectId, appID, partitionKey]");
    expect(appView).toContain("['steps', projectId, currentFocusAppID, currentFocusPartitionKey]");
    expect(appView).toContain("['annotations', projectId, appID, partitionKey]");
    expect(appView).toContain(
      "['annotations', projectId, currentFocusAppID, currentFocusPartitionKey]"
    );
    expect(appView).not.toContain("['steps', appID, partitionKey]");
    expect(appView).not.toContain("['annotations', appID, partitionKey]");
  });

  it('scopes the annotation editor step lookup by project and partition', () => {
    expect(annotationsSource).toContain('getApplicationLogsByPartitionQuery(');
    expect(annotationsSource).toContain("'partition-query'");
    expect(annotationsSource).toContain('partitionIdentityTag(editorPartitionKey)');
    expect(annotationsSource).not.toContain(
      'getApplicationLogsApiV0ProjectIdAppIdPartitionKeyAppsGet('
    );
  });

  it('keeps child/parent state-detail query keys project-scoped', () => {
    expect(stepListSource).toContain("['steps', props.projectID, props.appID, props.partitionKey]");
    expect(stepListSource).toContain(
      "['annotations', props.projectID, props.appID, props.partitionKey]"
    );
  });

  it('separates cached values that differ only by project identity', () => {
    const client = new QueryClient();
    const keyFor = (projectId: string) =>
      ['annotations', projectId, 'shared-app', 'PK-SHARED'] as const;
    client.setQueryData(keyFor('project-a'), ['ANNOT_PROJECT_A']);
    client.setQueryData(keyFor('project-b'), ['ANNOT_PROJECT_B']);
    expect(client.getQueryData(keyFor('project-a'))).toEqual(['ANNOT_PROJECT_A']);
    expect(client.getQueryData(keyFor('project-b'))).toEqual(['ANNOT_PROJECT_B']);
  });

  it('keeps annotation mutation refetch tied to the scoped query', () => {
    expect(appViewSource).toContain('await refetchAnnotationsData();');
    expect(appViewSource).toContain('refreshAnnotationData: refetchAnnotationsData');
  });

  it('enables focused queries when only the partition identity differs', () => {
    expect(appViewSource).toContain('focusIsDifferentApplication');
    expect(appViewSource).not.toContain('enabled: currentFocusAppID !== appID');
  });

  it('keeps edge-case partition identities distinct in keys and query args', () => {
    const identities = [null, '', 'null', '__none__', 'slash/app', '分区/Ω'];
    const tags = identities.map(partitionIdentityTag);
    expect(new Set(tags).size).toBe(identities.length);
    expect(partitionQueryArgs(null)).toEqual({ nonePartition: true });
    expect(partitionQueryArgs('')).toEqual({ partitionKey: '' });
    expect(partitionQueryArgs('null')).toEqual({ partitionKey: 'null' });
    expect(partitionQueryArgs('__none__')).toEqual({ partitionKey: '__none__' });
    expect(partitionQueryArgs('slash/app')).toEqual({ partitionKey: 'slash/app' });
    expect(partitionQueryArgs('分区/Ω')).toEqual({ partitionKey: '分区/Ω' });
  });
});
