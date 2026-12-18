// expect: reflection
class ReflectionJUnitCommonsUtilFqn {
    Object t(Object o, String n) throws Exception {
        return org.junit.platform.commons.util.ReflectionUtils.readFieldValue(o.getClass(), n, o);
    }
}
