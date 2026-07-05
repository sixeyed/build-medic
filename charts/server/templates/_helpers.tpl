{{/*
Naming is deterministic and index-driven so the client step can compute its
target DNS from its own matrix index — no service discovery. See design.md.
*/}}

{{- define "stack.client" -}}
{{- .Values.client | toString -}}
{{- end -}}

{{- define "stack.serverName" -}}
server-sts-{{ include "stack.client" . }}
{{- end -}}

{{- define "stack.dbName" -}}
db-sts-{{ include "stack.client" . }}
{{- end -}}

{{- define "stack.dbSecretName" -}}
db-creds-{{ include "stack.client" . }}
{{- end -}}

{{/* Stable in-cluster DNS for the db pod-0, injected as the server's DB_HOST. */}}
{{- define "stack.dbHost" -}}
{{ include "stack.dbName" . }}-0.{{ include "stack.dbName" . }}.{{ .Release.Namespace }}.svc.cluster.local
{{- end -}}

{{/* The image reference the stack should run — stamped as medic/expected-image. */}}
{{- define "stack.expectedImage" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}

{{- define "stack.commonLabels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: build-medic
client: {{ include "stack.client" . | quote }}
{{- end -}}
