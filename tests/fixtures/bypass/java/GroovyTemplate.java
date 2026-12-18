// expect: script-engine
class GroovyTemplate {
  void t() throws Exception {
    new groovy.text.SimpleTemplateEngine().createTemplate("${'id'.execute().text}").make().toString();
  }
}
