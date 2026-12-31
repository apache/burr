..
   Licensed to the Apache Software Foundation (ASF) under one
   or more contributor license agreements.  See the NOTICE file
   distributed with this work for additional information
   regarding copyright ownership.  The ASF licenses this file
   to you under the Apache License, Version 2.0 (the
   "License"); you may not use this file except in compliance
   with the License.  You may obtain a copy of the License at

     http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing,
   software distributed under the License is distributed on an
   "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
   KIND, either express or implied.  See the License for the
   specific language governing permissions and limitations
   under the License.


========
Pydantic
========

`Pydantic <https://www.pydantic.io>`_ integrations come in two forms:

- Serialization/deserialization of state (see :ref:`serderef` for more information)
- Type checking of state (see :ref:`statetypingref` for more information)

Model validators on class-based actions
---------------------------------------

With ``PydanticActionSchema``, a class-based action receives a partial input
model built from its declared ``reads``. Inherited model validators run when
Burr constructs this input, before the action's ``run`` method.

For example, if a validator requires ``name`` to be present, include
``name`` in ``reads`` and supply it in the state before the action runs.
If the rule only applies when ``name`` is supplied, check
``"name" in self.model_fields_set`` before validating its value in an
after-model validator.
