// expect: reflection
class ReflectionAttachAgent {
    void t(String pid, String jar) throws Exception { com.sun.tools.attach.VirtualMachine.attach(pid).loadAgent(jar); }
}
