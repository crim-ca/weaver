<%block name="head">
<head>
    <title>Weaver REST API - OGC API - Processes</title>
    <meta charset="UTF-8">
    <meta name="title" content="Weaver REST API - OGC API - Processes">
    <meta name="author" content="Francis Charette-Migneault">
    <meta
        name="description"
        content="Workflow Execution Management Service (EMS); Application, Deployment and Execution Service (ADES);
                 OGC API - Processes; WPS; CWL Application Package"
    />
    <meta name="version" content="${weaver.__meta__.__version__}">
    <meta name="source" content="https://github.com/crim-ca/weaver">
    <link rel="stylesheet" type="text/css" href="//fonts.googleapis.com/css?family=Open+Sans" />
    <link href="${request.static_url('weaver.wps_restapi:templates/static/style.css', _app_url=weaver.wps_restapi_url)}"
          rel="stylesheet" type="text/css" media="all" />
    <link href="${request.static_url('weaver.wps_restapi:templates/static/favicon.ico', _app_url=weaver.wps_restapi_url)}"
          rel="icon" type="image/x-icon" />
    % if job:
    % for link in job.links():
    <link rel="${link['rel']}" href="${link['href']}"
    % if link.get('hreflang'):
      hreflang="${link['hreflang']}"
    % endif
    % if link.get('title'):
      title="${link['title']}"
    % endif
    % if link.get('type'):
      type="${link['type']}"
    % endif
    />
    % endfor
    % endif
    <script type="text/javascript" src="https://ajax.googleapis.com/ajax/libs/jquery/2.1.1/jquery.min.js"></script>
    <!--
    Requirements for rendering JSON contents.
    -->
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/styles/stackoverflow-light.min.css">
    <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/highlight.min.js"></script>
    <script charset="UTF-8" src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/languages/accesslog.min.js"></script>
    <script charset="UTF-8" src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/languages/json.min.js"></script>
    <script charset="UTF-8" src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/languages/yaml.min.js"></script>
    <script>hljs.highlightAll();</script>
</head>
</%block>
