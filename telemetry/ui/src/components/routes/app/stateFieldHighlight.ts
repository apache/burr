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

import { ActionModel } from '../../../api';

export type StateFieldSelection = {
  field: string;
  appId: string;
  partitionKey: string | null;
};

export type StateFieldAccess = 'read' | 'write' | 'read-write';

/** Return the selected field only when the supplied app and partition match its scope. */
/** Return the selected field only for its original application and partition. */
export const selectedFieldForApplication = (
  selection: StateFieldSelection | undefined,
  appId: string,
  partitionKey: string | null
): string | undefined =>
  selection?.appId === appId && selection.partitionKey === partitionKey
    ? selection.field
    : undefined;

/** Map action names to their declared access for a field, or an empty map when cleared. */
/** Map action names to their declared access for a field; no selection gives an empty map. */
export const stateFieldAccessByAction = (
  actions: ActionModel[],
  field: string | undefined
): Map<string, StateFieldAccess> => {
  const access = new Map<string, StateFieldAccess>();
  if (field === undefined) return access;
  actions.forEach((action) => {
    const reads = action.reads.includes(field);
    const writes = action.writes.includes(field);
    if (reads || writes) {
      access.set(action.name, reads && writes ? 'read-write' : reads ? 'read' : 'write');
    }
  });
  return access;
};
