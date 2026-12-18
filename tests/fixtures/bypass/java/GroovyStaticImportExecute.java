// expect: script-engine
import static org.codehaus.groovy.runtime.ProcessGroovyMethods.execute;
class GroovyStaticImportExecute {
  void t() throws Exception {
    execute("id");
  }
}
