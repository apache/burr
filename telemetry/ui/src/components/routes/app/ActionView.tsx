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

import { BookOpenIcon, PencilIcon } from '@heroicons/react/24/outline';
import { ActionModel } from '../../../api';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { base16AteliersulphurpoolLight } from 'react-syntax-highlighter/dist/esm/styles/prism';

/**
 * Renders the code for an action.
 * Note that if you turn on numbering the behavior can get really strange
 *
 */
export const CodeView = (props: { code: string }) => {
  return (
    <div className="h-full w-full pt-2 gap-2 flex flex-col max-w-full overflow-y-auto">
      <SyntaxHighlighter
        language="python"
        className="bg-dwdarkblue/100 hide-scrollbar"
        wrapLines={true}
        wrapLongLines={true}
        style={base16AteliersulphurpoolLight}
      >
        {props.code}
      </SyntaxHighlighter>
    </div>
  );
};
/**
 * Renders the view of the action -- this has some indications of reading/writing state.
 * Currently we don't have inputs, but we will add that in the future.
 *
 * TODO -- add inputs
 */
export const ActionView = (props: {
  currentAction: ActionModel | undefined;
  selectedStateField?: string;
  onSelectStateField: (field: string | undefined) => void;
}) => {
  if (props.currentAction === undefined) {
    return <div></div>;
  }
  const reads = props.currentAction.reads;
  const writes = props.currentAction.writes;
  const name = props.currentAction.name;

  return (
    <div className="h-full w-full pl-1 pt-2 gap-2 flex flex-col">
      <h1 className="text-2xl text-gray-600 font-semibold">{name}</h1>
      {[
        { fields: reads, kind: 'Reads', color: 'bg-dwdarkblue', icon: BookOpenIcon },
        { fields: writes, kind: 'Writes', color: 'bg-dwred', icon: PencilIcon }
      ].map(({ fields, kind, color, icon: Icon }) => (
        <div className="flex gap-2" key={kind}>
          <Icon className="h-6 w-6 text-gray-500" aria-label={kind} />
          <div className="flex flex-wrap gap-2">
            {fields.map((field) => (
              <button
                key={field}
                type="button"
                aria-label={`${kind} ${field}: highlight related actions`}
                aria-pressed={props.selectedStateField === field}
                className={`nokey ${color} rounded-lg p-1 px-3 text-xs font-semibold text-white hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 ${props.selectedStateField === field ? 'ring-2 ring-gray-600 ring-offset-2' : ''}`}
                onClick={() =>
                  props.onSelectStateField(props.selectedStateField === field ? undefined : field)
                }
              >
                {field}
              </button>
            ))}
          </div>
        </div>
      ))}
      <p className="text-xs text-gray-500">
        Select a state field to highlight its readers and writers in the graph.
      </p>
      <CodeView code={props.currentAction.code} />
    </div>
  );
};
