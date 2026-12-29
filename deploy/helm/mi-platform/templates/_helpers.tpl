{{/* Common labels for a component. Call with (dict "root" $ "name" "api") */}}
{{- define "mi.labels" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/part-of: mi-platform
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .root.Chart.Name .root.Chart.Version }}
{{- end -}}

{{- define "mi.selector" -}}
app.kubernetes.io/name: {{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
{{- end -}}

{{/* Image reference for an images.<key> entry. Call with (dict "root" $ "key" "core") */}}
{{- define "mi.image" -}}
{{- $img := index .root.Values.images .key -}}
{{- if not $img -}}{{- fail (printf "images.%s is not defined" .key) -}}{{- end -}}
{{- $tag := $img.tag | default .root.Values.global.imageTag -}}
{{- if $img.external -}}
{{ $img.repository }}:{{ $tag }}
{{- else -}}
{{ .root.Values.global.imageRegistry }}{{ $img.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}

{{/* Is a component deployed? Call with (dict "root" $ "c" $component) */}}
{{- define "mi.on" -}}
{{- if and .c.enabled (or (not .c.lab) .root.Values.lab.enabled) -}}true{{- end -}}
{{- end -}}

{{/* A probe block from the component's probe spec. Call with (dict "spec" $p "ready" false) */}}
{{- define "mi.probe" -}}
{{- $p := .spec -}}
{{- if and .ready $p.ready }}
httpGet: {path: {{ $p.ready }}, port: {{ $p.port | default 8000 }}}
{{- else if $p.http }}
httpGet: {path: {{ $p.http }}, port: {{ $p.port | default (index .ports 0).port }}}
{{- else if $p.exec }}
exec:
  command: {{- toYaml $p.exec | nindent 4 }}
{{- else if $p.tcp }}
tcpSocket: {port: {{ $p.tcp }}}
{{- end }}
initialDelaySeconds: {{ $p.initialDelaySeconds | default 10 }}
periodSeconds: {{ $p.periodSeconds | default 10 }}
timeoutSeconds: {{ $p.timeoutSeconds | default 8 }}
failureThreshold: {{ $p.failureThreshold | default 6 }}
{{- end -}}
