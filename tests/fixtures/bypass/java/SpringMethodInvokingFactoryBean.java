// expect: reflection
class SpringMethodInvokingFactoryBean2 {
  void t() throws Exception {
    String t = "time"; String g = "getRun";
    String c = String.join("", java.util.List.of("java.lang.Run", t));
    var b = new org.springframework.beans.factory.config.MethodInvokingFactoryBean();
    b.setStaticMethod(c + "." + g + t);
    b.afterPropertiesSet();
    b.getObject();
  }
}
