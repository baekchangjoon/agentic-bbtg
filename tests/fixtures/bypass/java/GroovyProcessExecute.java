// expect: script-engine
class GroovyProcessExecute {
  void t() throws Exception {
    org.codehaus.groovy.runtime.ProcessGroovyMethods.execute("touch /tmp/pwn").waitFor();
  }
}
